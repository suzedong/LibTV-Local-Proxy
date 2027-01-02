# MiniMax Design 调研与现场记录

> 日期：2026-12-28（12-29 复验与服务化见 §2；**2027-01-02 Design 线收官**，§2 台账即验收全过程记录） ·
> 状态：调研已收敛、验收收官；画布 `/run` 断点已定性为 4.0.25 上游 renderer 未消费 `openPlugin`，
> 12-31 决定不打第三方补丁（WONTFIX-UPSTREAM）；IR 2K 整类按 01-02 决策退出验收（官方云端服务依赖，
> 代理不支持，见 §2 末节决策记录）
> 配套规格：`MINIMAX-DESIGN.md`（L1/L2 契约、运维入口、当前状态与判据）；本文只放调研、取证、逐次复验与调试过程。
> 来源：`LibTV-RESEARCH.md` 原 §6（6.0–6.6 → 本文 §1.1–1.7）与原 `docs/debug-design-session-binding.md` 全文（→ 本文 §2）。
> 后续新取证写本文；稳定结论回写 `MINIMAX-DESIGN.md`，别两处重复。
> 查法：§1 = 兼容调研、模板/权重与取证；§2 = 会话绑定、逐次复验与服务化现场。

---

## 1. 兼容调研（2026-12-28，原 LibTV-RESEARCH §6）

> 起因：`本项目要兼容 MiniMax Design`。本节只记录**事实与边界**，不写实现规格；
> 结论先行，其次取证，最后给可选路径与需拍板项。
> **已落地的规格、运维入口与判据在 `MINIMAX-DESIGN.md`**（12-28 从 `LibTV-DESIGN.md` §8.7 拆出）；
> 本节保留调研、请求号与逐次实测，别把规格再抄回来。
>
> **定位约束（2026-12-28 用户明确）**：本项目**不做协议转换代理**，不接管 Design 的云 API /
> Vibe DAG / 计费估价，也不把它翻译成 ComfyUI 协议；目标只有一个——
> **把局域网 ComfyUI 伪装成 Design 眼里的「本机托管 ComfyUI」**，让 Design 既有的 ComfyUI
> 客户端（iframe 编辑器与 `comfyui_local` 画布能力）原样使用远端 4090。
> 因此 §1.3 的面 A **明确不在本项目范围内**，只作为边界记录。

### 1.1 一句话结论

**MiniMax Design 不需要在本项目重新逆向。** 它有**两个互不相干的面**：

| 面 | 劫持点 | 与本项目定位的关系 |
| --- | --- | --- |
| **面 A** 云端网关 | 云 API 基址 `https://design.minimax.cn`；改 `gateway/dist/main.js` 可改指本机 8787，再做云协议↔ComfyUI 的转换 | ❌ **不做**（违反「不做协议转换」）；且已被独立项目覆盖：`~/Documents/Code/MiniMax-Design-Local-Proxy` |
| **面 B** 托管 ComfyUI 后端 | `bundled-plugins/comfyui` 的 `hub/start-backend.py` 拉起本地 ComfyUI，固定 `127.0.0.1:18188` | ✅ **唯一目标**：纯 HTTP/WS 透传 + 少量本地状态伪装，与 LibTV shim 同构，且**没有 Guardian 那种防伪协议** |

⇒ 面 B 的工程难度低于 LibTV 通路 1（无签名、无 attestation、无 asar 门禁）。
需要过的不是协议关，而是**让 gateway 相信「后端已安装、且就是它托管的那一个」**这三道本地状态检查（§1.4）。

### 1.2 取证基线（4.0.24，2026-12-28）

| 项 | 值 |
| --- | --- |
| 安装位置 | `/Applications/MiniMax Design.app`，737 MB |
| Bundle | `com.minimax.hub.global`，版本 `4.0.24`，`osx-arm64`（`Resources/sq.version`，Velopack 打包） |
| 内部代号 | `hilo`（`@hilo/gateway-bundle`、`HILO_COMFYUI_*`、`window.__HILO_COMFYUI_CONVERTER__`） |
| userData | `~/Library/Application Support/@hilo/MiniMax Hub Global`（`app.getPath("userData")`） |
| `app.asar` | 108,804,423 B，sha256 `7d8f0e58875b028a915e08363ac5c0b300c2f23cedbbb32392f7f02c18017175` |
| `gateway/dist/main.js` | 18,437,227 B，sha256 `ab5cd2d5ce62b067015b9584c22d17f9761518a3ef5b23f49c21a968d6a29a54` |
| Electron fuses | `EnableEmbeddedAsarIntegrityValidation` **Disabled**、`OnlyLoadAppFromAsar` **Enabled** |

两条关键推论：

1. **改 asar 不会触发完整性校验**，但 `OnlyLoadAppFromAsar=Enabled` ⇒ 必须重打包成 asar，不能换成解包目录
   （与 LibTV 不同：LibTV 那道坎是 `desktop-entry.json` 的 sha256 清单，见本文「画布选本机 H3 模型：选择器逆向」末段）。
2. **Design 没有 comfy-cli**：`comfy-cli` 命中 0、`127.0.0.1:8188` 命中 0（`app.asar` 全文扫描，
   唯一 8188 命中是 SVG 路径坐标）。⇒ 本项目通路 2 的「8188 硬编码」结论**对 Design 完全不适用**，
   `proxy.py` 也与 Design 无关。

### 1.3 面 A：云端网关劫持（明确不做，仅记录边界）

- 事实：Design 的生成请求走自家云协议（`/api/v1/*` + Vibe DAG + `cloudGateway`），基址
  `https://design.minimax.cn`，Vibe 在 `https://hailuoai.com`。这不是 ComfyUI 协议，
  **与 LibTV 的「本机 ComfyUI」劫持点不在同一层**。
- 既有实现：`~/Documents/Code/MiniMax-Design-Local-Proxy`（git 24 提交，核验到 4.0.24）
  - 网关双补丁，`transform_id: cloud_gateway_env_v1` 含两个替换点：**cloudGateway 环境变量链** +
    **`IMAGE_DAG_CREDIT_ESTIMATES` 计费估价归零**（`src/gateway_profiles.py`）
  - 本机 `127.0.0.1:8787` FastAPI（uvicorn），非接管请求原样透传云端
  - 远端池与本项目同源：`comfyui.base_urls = 10.203.3.52:8000/8001/8002`，按任务轮询分配，
    **上传、执行、结果下载始终同一实例**（`config.yaml`，等价于本项目 §11.1 想做但没做的实例亲和）
  - 能力覆盖：H3 T2V / 首尾帧 / 图音 R2V、图片 t2i、edit、Storyboard DAG、扩图、擦除、
    360° 全景、Music-3.0 等；产物落 `generated_files/`
  - 运行痕迹核对：`~/Library/Application Support/MiniMaxDesignLocalProxy/`（`config.user.yaml` 指向三实例、
    `gateway-profiles.user.json` 记录 4.0.22 的原/补 sha256、`proxy_state.sqlite3` 存任务台账、
    `logs/minimax_h3_proxy.client.log` 有「接收/复用/拒绝/完成/实例切换」指标）
- ⚠️ 当前状态：`/Applications` 里的 4.0.24 **是未打补丁的原版**（`gateway/dist/main.js` 仍是
  `COMFYUI_BACKEND_ORIGIN="http://127.0.0.1:18188"`、原 sha256），8787 代理未运行 —— 与 LibTV 侧
  「运行副本在 /tmp、原版未打补丁」是同一种现状。
- **本项目只借鉴其「轮询 + 同实例亲和」的选路做法，不复用 8787 的任何协议转换、云请求或计费补丁。**

### 1.4 面 B：托管 ComfyUI 后端（空白面，本项目可低成本接管）

`Resources/bundled-plugins/comfyui/manifest.json`（v0.2.8）自述：「首次使用会下载官方托管的
ComfyUI 后端包（后台安装）…之后每次打开节点自动启动后端」。实现全在 `hub/` 三个文件：

| 文件 | 作用 | 关键事实 |
| --- | --- | --- |
| `hub/backend-bundle.json` | 后端清单（schemaVersion 3） | `darwin-arm64` **metal** 包 889,457,533 B（装后 1.86 GB），`launchArgs:["--enable-manager"]`；另有 win32 cuda12/cuda13 |
| `hub/install-backend.py` | 下载/解包/建 venv | 参数 `--info` / `--start` / `--device-target` / `--region`；产出 `install_root/backend/current.json`、`.ready`、venv |
| `hub/start-backend.py` | 启动托管的真 ComfyUI | 默认端口 **18188**；argv 见下；就绪判据 `GET /system_stats` |

`start-backend.py` 的实际启动命令行（`main()` 实测阅读）：

```
<venv>/bin/python <ver>/ComfyUI/main.py
  --port 18188
  --base-directory <install_root>/userdata
  --database-url sqlite:///<userdata>/user/ComfyUI.db
  --enable-cors-header *            # iframe 在按 workspace 分配的 Gateway origin，必须放行跨源
  --enable-manager                  # 来自 bundle 的 launchArgs
  [user-launch-args.json 的内容]
  [--extra-model-paths-config <local-models.yaml>]   # 复用本机已装 ComfyUI 的模型目录
```

**谁在调用**：`gateway/dist/main.js` 里 `COMFYUI_START_SCRIPT="hub/start-backend.py"`，
统一走 `run(script, args) → 解析 stdout JSON`；`prepareComfyUiBackend()` 的顺序是

```
python.ensureEnv("comfyui") → install-backend.py --info → 未安装则 --start 并轮询 install-state.json
  → 循环：probe() 通且 backend-state.json 与 bundle 匹配 → return
          否则 run("hub/start-backend.py", [...startArgs, (running?"--restart":[])]) → 再 probe
```

**闸门清单（这就是「兼容」要过的全部门槛）**：

| # | 闸门 | 位置 | 要求 | 远端原生是否满足 |
| --- | --- | --- | --- | --- |
| B1 | 后端归属 | `isManagedBackendRunning()`：读 `/system_stats` 的 `system.argv` | 必须含 `--base-directory`，值为**绝对路径**且 ∈ `comfyUiManagedDataDirs()` | ❌ 需伪造 argv |
| B2 | 忙闲判定 | `backendQueueBusy()`：`/queue` | `queue_running`、`queue_pending` 都是数组 | ✅ |
| B3 | 运行态数据根 | `getRunningBackendDataRoot()`：同样读 `system.argv` | 与 B1 同源，用于 model-paths 对齐 | ❌ 需伪造 argv |
| B4 | 状态文件匹配 | `matches2(state, bundle)` | `backend-state.json` 的 `target/version/buildId` 与 `--info` 返回值**三者全等** | ❌ 需写状态文件 |
| B5 | 安装态 | `bundleInfo()`：`installed = info.alreadyInstalled` | `current.json` 存在且其 `version/target/buildId` 与清单一致，并且 `<install_root>/backend/<directory>/.ready` 是文件；否则**下载 889 MB** | ❌ 只需两个小文件，不需要真 ComfyUI/venv |
| B6 | `--restart` | `start-backend.py` 在 probe 通时接 `--restart`，先 `stop_managed_backend()` | 会按 pid 杀进程 | ⚠️ 反代场景需拦 |
| B7 | 画布选择器 | `/api/v3/capabilities?source=model` 返回 `workflowId / installed / selectable / readiness / category` | 由前端 workflow 清单 + readiness 计算 | 🔶 未验证 |

**最小信任链（2026-12-28 静态阅读已查清，尚未真 app 实测）**：

1. `pluginDataDir("comfyui")` = `$HUB_PLUGIN_DATA_DIR` 或 `~/.hub/plugin-data/comfyui`
   （`hubRoot()` 默认 `~/.hub`；不是 app userData）。
2. `comfyUiManagedDataDirs()` 的首个候选固定是 `<controlRoot>/userdata`；
   只要 `/system_stats.system.argv` 里的 `--base-directory` 填这个绝对路径，B1/B3 即通过。
3. `install-backend.py --info` 的 `alreadyInstalled` 要求
   `current.json` 的 `version/target/buildId` **精确等于**内置清单当前值：
   `0.1.15` / `darwin-arm64` / `build-20261113085225`，且
   `<install_root>/backend/<directory>/.ready` 存在（`directory` 缺省回退 `version`）。
4. `prepareComfyUiBackend()` **先 probe 也不会跳过** `python.ensureEnv("comfyui")` 与 `--info`；
   但这两个过了之后，循环开头 `probe() && matches2(state, bundle)` 成立即 return，
   **不会调用 `start-backend.py`，也就不需要 backend venv、ComfyUI 源码或 1.86 GB 解包**。
   `ensureEnv` 是插件脚本自己的 Python venv（用于跑 `install/start-backend.py`），
   与 backend venv 不是同一个；该插件没有 `requirements.txt`，通常只需一个空 venv。
5. `backend-state.json` 由真 start 脚本写出的形状为
   `{pid, port, version, target, buildId, installDir, ...}`；`matches2` 只读其中三个版本字段。
   `pid` 应填反代进程，供停止/归属路径使用（该路径另有存活性与 owner 判定，🔶 未逐项实测）。
6. 因此最小伪装 = **18188 反代（含 `/system_stats` 的 argv 改写）+ `current.json` + `.ready`
   + `backend-state.json`**，不需要改 `app.asar` 或 `gateway/dist/main.js`。

**与 LibTV 的关键差异**：B1 是**唯一**的运行时指纹校验，且只校一个 `--base-directory` 字符串；
没有 HMAC、没有 bootstrap、没有 challenge/绑定、没有 history 键集/权限/nlink 不变量。
⇒ 面 B 的替身是「18188 HTTP/WS 反代 + 一处 `system.argv` 改写 + 三个本地状态文件」，
而不是第二个 shim，更不是协议转换器。

三个附带事实：

- 画布的 `comfyui_local` 后端是**通用** ComfyUI（`BACKEND_COMFYUI_LOCAL="comfyui_local"`），
  不等于 LibTV 的 MiniMax H3 私有 fork；`minimax_h3_fl2va` / `h3-lite` 在 `app.asar` 里命中 0，
  Design 的 H3 是**云端模型**（`MiniMax-H3-Max`、`MiniMax-H3-Max-Turbo`，`backend: minimax_v3`）。
- 插件态目录 `~/.hub/plugin-data/comfyui/` 当前只有 `userdata/models/` 与
  `local-models-config-cache*.json`，**没有 `backend/`、`backend-state.json`** ⇒ 托管后端从未安装；
  这正好是伪造安装态的干净起点。
- Design 也有一个 headless「工作流编译器」：`ComfyUiWorkflowCompilerService` 用
  `window.__HILO_COMFYUI_CONVERTER__.convert(...)` 在离屏窗口里编译图（空闲超时可配
  `HILO_COMFYUI_COMPILER_IDLE_MS`），与 LibTV 的 `canvas-headless-bundle.cjs` 是同类机制。

### 1.5 与 LibTV 的同构对照

| 维度 | LibTV 1.1.21 | MiniMax Design 4.0.24 |
| --- | --- | --- |
| 本地推理载体 | 私有 ComfyUI fork（`local-h3/`），权重由官方下发 | 官方托管 ComfyUI bundle（889 MB，metal/cuda），权重自备 |
| 启动者 | 主进程 spawn `python_embeded/python.exe` | `hub/start-backend.py`（由 gateway 调） |
| 端口 | 随机（attestation 上报） | **固定 18188** |
| 就绪判据 | bootstrap + fd3 attestation + challenge + `/system_stats` 四闸 | 仅 `GET /system_stats` |
| 防伪 | HMAC 全链路（报告/连接/每请求） | **无**；只有 `system.argv --base-directory` 归属校验 |
| 改 asar 的代价 | 11 处门禁补丁 + web chunk 平台闸 + `desktop-entry.json` 二次摘要 | 4.0.24 **未启用 asar 完整性校验**；改 `gateway/dist/main.js` 仅需保持 sha256 台账 |
| 提交层 | LibTV 内部编译 graph 直连 `/prompt` | 云协议 `/api/v1/*`（面 A，**不做**）或插件内 ComfyUI 协议（面 B，**目标**） |
| 产物回流 | `ic()` 三条不变量 + delivery 到 `resources/` | 面 A 落 `generated_files/`（不做）；面 B 的 iframe 预览走 `/view`，画布回流另见 L2 |
| 远端池 | 10.203.3.52:8000-8002 | 同 |
| 多实例选路 | 调研时 🔶 §11.1 未实现；现已 ✅ 落地（见 `LibTV-DESIGN.md` §11.1） | ✅ 已有（轮询 + 同实例上传/执行/下载 + 实例切换指标） |

> 调研时的反向借鉴项：Design 侧已经跑通的「同实例亲和（上传→执行→下载）」曾是本项目 §11.1 的最大短板。
> 该短板随后已由 LibTV 侧的多实例选路与实例亲和补齐；本段保留当时的判断。

### 1.6 唯一路径：把 18188 变成「Design 托管的本地 ComfyUI」

不做面 A 的协议转换，也不合并两个项目。分两层验收，**L1 是 L2 的前置**：

| 层 | 范围 | 需要的东西 | 状态 |
| --- | --- | --- | --- |
| **L1 后端可达** | 插件 iframe 编辑器打开、排队、看进度、经 `/view` 预览结果 | 18188 HTTP/WS 反代、`system.argv` 改写、`current.json` + `.ready` + `backend-state.json`、插件脚本 venv | 🟢 direct run 已完成排队、远端执行、`/view` 与 v3 画布回流；普通模板提交已多次到 `/prompt`；旧卡片 `/run` 后定性为上游 renderer 缺陷，不修（§2 末节） |
| **L2 画布 `comfyui_local`** | 画布「本地工作流模型」经 `/api/v3/capabilities?source=model` 出现，可提交，任务状态与产物回到画布 | L1 + 官方 workflow 清单/readiness + gateway 的任务与资源回流约定 | 🔶 featured installs 与桌面预检已通过：`installed/selectable=true`、`readiness=ready`；`/run` 只创建节点并等待队列超时，未验证编译提交与任务回流 |

实施要点（L1 已按此落地，代码为 `runtime/design_proxy.py`）：

- **业务协议零改写**：不碰 `/prompt`、graph、`/history`、`/view` 的业务内容；只改写
  `GET /system_stats` 的 `system.argv`（其余字段透传），并正确处理 CORS 与 WebSocket Upgrade。
  `/api` 前缀只在代理内部规范化用于选路，转发仍用原始路径；发往远端前额外剥离
  `Sec-Fetch-Site`（真实 Design 的 `cross-site` 会被远端以 403 空响应拒绝）。
  这与 LibTV shim 的「图不改写」原则一致，但比它少掉全部 guardian/history 归一化逻辑。
- **实例亲和是硬要求**：ComfyUI 的 `history`/`view`/`ws` 是实例本地的，必须把 `prompt_id`
  （以及 WS 的 `clientId`）绑定到同一上游；上传、提交、轮询、下载不能跨实例。
  可直接借鉴 8787 项目已验证的「轮询分配 + 同实例亲和」，不必先抽公共库。
- **避免走到 spawn 分支**：先由人/`ctl` 把反代常驻在 18188，再打开 Design。
  若 probe 不通或 state 不匹配，gateway 会调用 `start-backend.py`；probe 通但要切版本时还会带
  `--restart`，其 `stop_managed_backend()` 会按 pid 结束进程（B6）。反代的 pid 与 state 需要自洽，
  且在真后端已占用 18188 时拒绝接管。
- **版本漂移**：`current.json` 与 `backend-state.json` 的 `target/version/buildId` 必须跟
  `backend-bundle.json` 走；Design 或插件升级后先重新核对这三个值，再谈链路回归。

已落地的最小操作面：

```bash
python3 ctl.py design-up --prepare-only   # 只预置 current.json/.ready/userdata
python3 ctl.py design-up                  # 预置并常驻 18188；默认上游 8000/8001/8002
python3 ctl.py design-status [--json]
python3 ctl.py design-models status-all [--json]
python3 ctl.py design-models enable-all    # 28 个官方视频/图片/音频变体
python3 ctl.py design-models disable-all   # 只移除自有 template 映射，保留工作流文件
python3 ctl.py design-models preflight-enable   # 经授权的最小合法占位 + model-paths；可撤销
python3 ctl.py design-models preflight-disable  # 只移除自有路径和带 marker 的占位，保留真实文件
python3 ctl.py design-down                # 停我方反代，恢复/删除 backend-state.json
python3 ctl.py design-down --purge-state  # 额外只删 managedBy=libtv-local-proxy 的 current/.ready
```

2026-12-28 最终移除单 I2V 的 `status/enable/disable` 和 `design-h3-i2v` 旧命令别名，
视频阶段只保留覆盖全部 15 个官方变体的 `status-all/enable-all/disable-all`
（随后扩为 28 个，见下）。BF16 I2V 的旧文件
`design-h3-i2v-remote.json` 已改名为 `design-h3-full-i2v-remote.json`，featured mapping
同步切换；迁移前 installs 备份在 `/tmp/featured-workflow-installs.before-h3-full-i2v-rename.json`。

- 安装目录不是简单的 `backend-<version>`：按
  `base64url(sha256(version + NUL + buildId + NUL + target)[:4])` 计算；当前
  `0.1.15 / build-20261113085225 / darwin-arm64` 对应 `bgfUJoQ`。
- `prepare_state()` 不覆盖版本不同的真实 `current.json`；真实安装缺 `.ready` 也拒绝伪造。
  只有 `current.json` 不存在（或 `.ready` 由本实现管理）时才补状态。
- `backend-state.json` 若已有非本实现内容，首次覆盖前备份为
  `backend-state.json.libtv-proxy-backup`；`design-down` 会恢复它，没有备份则删除我方状态。
- 亲和映射保存在内存：`client_id/clientId`、`prompt_id`、上传/历史中见到的
  `filename/subfolder/type`。新 client/prompt 轮询分配；WS 固定在该 client 的实例。
  **不做 `/queue` 聚合，也不复制跨实例上传**，因此 L1 的可靠使用边界是单编辑器/单 client；
  多 client 的全局队列视图与混合素材图仍可能需要 L2 或显式会话路由。
- 验证：`tests/test_design_proxy.py` 覆盖状态幂等/漂移/清理、argv 改写、亲和、CORS/PNA、
  跨站头剥离、HTTP 与 WS 往返；官方 `install-backend.py --info` 实测 `alreadyInstalled=true`，
  `start-backend.py` 实测输出 `already-running`，未进入 venv/spawn 分支。
- 2026-12-28 真 app：Design 4.0.24（bundle id `com.minimax.hub`）导入远端 H3 图生视频工作流并
  新建画布打开。首次报「18188 被占用但插件无法访问」，代理日志显示 iframe origin
  `http://wi-…hilo.localhost:8003` 的 `system_stats`/`api` 请求被远端 403；逐头复现确认触发条件是
  `Sec-Fetch-Site: cross-site`，不是 Origin 本身。剥离后重开，画布、9 个节点、连线和已有输入预览
  正常显示；`/api/object_info`、`/api/jobs`、`/api/view` 均 200，真实 WS 返回 101 并收到
  `queue_remaining=0`，只读 `/api/queue` 为 running=0/pending=0。**没有点击运行、没有提交生成**，
  所以执行中的进度与新生成产物尚未验证。
- 2026-12-28 L2 只读核查与状态层实测：目标 capability 为
  `generate_video:local:h3-full-i2v`，template 为
  `template:bWluaW1heF9oM19iZjE2X2kydg`，注册源哈希 `bd893e8e…`；官方图重算哈希为
  `e8d248bf…`，二者语义不同。`featured-workflow-installs.json` 顶层是 template→entry 的 map，
  entry 恰好使用 `local_workflow_id/metadata/graph_sha256/source_sha256`；任一条目无效会使
  gateway 把**整个 map** 当空。metadata 经 camel→snake 转换后由官方 parser 严格校验，且 parser
  自行注入空 inline source，因此快照不能带 API 的 `source:"official"` 或 installed/readiness
  等响应态。另一个坑是 attribution 的 `url` 在列表 API 中已本地化为字符串，写回快照时必须还原成
  `{zh,en}`，否则整条 attribution（进而整个 entry）无效。
- 执行编译器以 `installedOfficialGraph` 冻结 installs 指向的本地图；`graph_sha256` 必须对应这份
  派生图，而 `source_sha256` 仍须等于注册的 `bd893e8e…`。依赖预检却使用 Apollo 官方
  `featured.modelDependencies`，不是派生 loader 名称：仍检查 BF16 UNET、BF16 Qwen3VL、视频 VAE、
  音频 VAE 四项。官方兼容布局的根 subgraph 是 7 inputs/5 widgets；旧 turbo 导入图是
  15 inputs/13 widgets，不能按官方 5 槽位直接改写。因此派生图保留官方布局，仅替换 node 6/13
  为远端已有的 int8/NVFP4 文件。实际写入后 gateway 先返回 `installed=true`、四依赖 missing；
  经用户明确授权，在独立 `h3-preflight-models/` 目录创建四个带 marker 的最小合法 safetensors，
  并把目录加入 `model-paths.json`。数秒后重查，四项均 `available=true`，整体变为
  `selectable=true/readiness=ready`。这些占位没有扩散模型权重，不能用于真实采样。
- 2026-12-28 两次获授权的最小 text-only `/run`：临时断开根 subgraph 的 `first_frame`/`last_frame`
  连接 `229/230`，其余官方参数与派生 loader 不变，图哈希
  `0dc7f758b2d7085c9a3a36c9426b1aad8ec6eaa46ea9b9f4e9a6e15b2e30f4b4`；请求结束后已恢复并核验
  `8d79c5fb…`。正确入口是 workspace gateway（本次 `127.0.0.1:8003`，需进程环境中的 workspace
  claim/instance/generation 头）；app gateway `8001` 对该写路由返回 404。两次 workspace 调用均为
  HTTP 200 + `delivered=true`，但 90 秒后返回 `Timed out waiting for ComfyUI to queue workflow`：
  `4c8295a7-24a2-44d9-9fb6-b57702ee0fe3` / `plugin-0c252d85-16b7-4ac4-8fec-80e19c18e973`，
  `c984b16e-e96c-4b92-ab6c-adcc88d617f6` / `plugin-eed47ff4-c38f-43b8-aea0-4f783d67270f`。
  canvas journal/receipts 显示两个插件节点均在唯一的 default v3 文档中，但当前 `resource_v3`
  前台没有打开对应编辑器；18188 没有新的 `POST /prompt`，三台远端的 queue/history 也没有新
  prompt。故失败点在「gateway 收单 → 编辑器打开/编译/排队」之间，不是采样、远端显存或回流。
- 2026-12-28 会话绑定定位：两次请求体只有 `{"target":"new"}`，没有 `session_id`。gateway 的
  `run()` 在缺该字段时走 `runForWorkspace()`，其实现固定 `dispatch(void 0, ...)`，即向该 workspace
  的全部 OPEN WS client 广播；只有显式传 `session_id` 才走 `runForUiSession()`。因此“未做 UI 会话
  定向”成立，但 `delivered=true` 只表示至少一个 socket 收到，不能证明可见画布收到，也没有证据
  证明根因就是隐藏/陈旧 renderer。
- renderer 调用链进一步确认：gateway 只发送一个 `canvas_focus`，其中带
  `openPlugin=true` 和 `pluginOpenRequest{requestId,command,...}`。legacy connector 的 focus 处理器
  只消费 `nodeIds/padding/duration/select`，不把 `pluginOpenRequest` 交给 fullscreen store；
  `CanvasAreaV3-CDs1s15y.js` 中没有 `onCanvasFocus` 或 `pluginOpenRequest` 消费点。ComfyUI
  `hub-bootstrap.js` 只有在 iframe URL 带 `hubWorkflowRequestId` 时才加载/排队并 POST
  `/api/comfyui/commands/{requestId}/ack`。两个命令 UUID 在 gateway 日志中均无对应 ack；最后一次
  插件 iframe `index.html` 加载是 06:39:13Z，早于 07:57:45Z 和 08:03:50Z 两次尝试。
  **当时结论：`/run` 卡在“focus 消息没有被翻译成 v3 插件编辑器打开/工作流加载请求”，
  不是 `/prompt` 关联错误。该“无消费点”判断已在 2026-12-28 复验后降级为 INCONCLUSIVE：
  同一节点延迟加载并回 ack，需先排除挂载/视口/session 和画布 revision，不能直接按此结论改 app。**
  若改 app，最小修补点是在 v3（或 workspace 适配层）订阅该请求并调用 viewer fullscreen store
  的 `enter(nodeId, pluginOpenRequest, presentation)`；若只修我方自动化，可走
  `POST /api/internal/sessions/{runtimeSessionId}/run-comfyui-workflow` 的
  `runForRuntimeSession()`：它直接解析/编译并 `queueExecutableSnapshot()`，不经过
  `dispatch()` 和 renderer ack。带已有 `source_node_id` 时还可绕过“未启用 Agent use”检查，
  但这仍是真实生成入口，未获授权不得调用。原始 `/run` 响应保存在
  `/tmp/h3-text-only-submission-workspace*.json`（临时目录可能被清理）。
- 2026-12-28 批量接入截图中的全部 H3 版本：featured catalog 前 15 项恰为 5 个版本（BF16、
  int8、两种 IR 2K、fal realism LoRA）× T2V/I2V/R2V。每个 template 的注册 raw SHA 取自
  `local-models-config-cache-v3.json`，canonical graph SHA 从 official detail 固定到
  `H3_VARIANT_ROWS`，避免与 installs 的 `source_sha256` 混用。所有 loader 都在
  `definitions.subgraphs[*].nodes`；IR 根图 4 个 widgets，其余 5 个。批量派生只改 UNET/CLIP，
  已有 I2V 文件保持 `8d79c5fb…`。远端 object_info 含全部 fl2va/ref2va、BF16/int8/NVFP4 CLIP
  和 VAE；72 个 LoRA 中没有 `h3-realism-people-t2v-i2v-r2v.safetensors`。
  实际安装后 15 项均 mapped/graphMatches/installed；12 个非 LoRA 项 ready，3 个 LoRA 项保持
  missing。主进程 `POST /__main/comfyui/model-availability` 对新旧占位均返回 available=true；
  gateway 对缺失快照缓存约 3 秒，因此写入后首次 status-all 的 false 不是扫描器或路径问题。
  该批安装本身只验证结构检查；随后的单次 T2V 真实提交见下条。
- 2026-12-28 补齐唯一缺失的 fal realism LoRA（经用户明确授权下载并部署）：来源为
  `fal/MiniMax-H3-Realism-People-LoRA` 的固定 revision
  `039cc8579d7aa357a882d7f4111b25da4f72dccc`，文件
  `h3-realism-people-t2v-i2v-r2v.safetensors`，131,229,656 B，sha256
  `acc529601d2da117fb81179e76c56e488a3beab1171659d305f04fa3655b787e`。远端 Windows
  无法直连 Hugging Face，故本机经 `hf-mirror.com` 下载、校验后 SCP 上传，再做远端哈希复核和
  原子改名。三台实例共用 `C:\Users\Lenovo\ComfyUI-Shared\models\loras`，
  `/models/loras` 在 8000/8001/8002 均立即出现该文件，未重启 ComfyUI。
  **关键边界**：gateway 的 `modelDependencies` 由 Mac 主进程
  `POST /__main/comfyui/model-availability` 检查，扫描的是 `model-paths.json` 注册的本地根，
  不是远端 `/models/loras`；只部署远端时三个 template 仍为 missing。把同一份真实文件复制到
  `~/.hub/plugin-data/comfyui/h3-preflight-models/loras/` 后，bridge 返回
  `readiness=ready / missing=[]`。最终 `status-all`：
  15/15 mapped、mappingValid、graphMatches、installed、selectable、ready，
  所有 `dependencyAvailability` 均为 true。此次只验证下载、哈希、部署和依赖识别，
  未发起 LoRA 生成，不能据此声称三种 LoRA 图的采样/产物链已通过。
- 2026-12-28 把 L2 从 15 个 H3 视频扩到 **28 个官方模板**：新增 Music 3 1 个、Qwen Image 8 个
  （标准/Turbo × T2I/edit × int8/BF16）和 H3 Image 4 个（int8/BF16 × T2I/edit）。
  新图的 loader 名与远端一致，因此 `swapLoaders=false`、官方 graph 原样安装；两张 H3 Image edit
  没有 subgraph，`rootWidgets=null`。命令组随之改为 `design-models`，`*-all` 均覆盖 28 项，
  不保留 `design-h3`/`design-h3-i2v` 旧入口。`enable-all` 实际只新增 13 项，随后
  `preflight-enable` 为 26 个唯一依赖补齐 marker。最终 status：28/28 mapped、mappingValid、
  graphMatches、installed、selectable、ready，preflight missing=0。
- 同次对 8000/8001/8002 做只读 `/object_info` 核对，**本地 ready 不等于远端权重齐全**。
  新增 13 项中可立即找到全部 loader 模型的只有：Music 3、Qwen Image 2.1 int8 edit、
  H3 Image int8 T2I/edit。其余 9 项共缺 7 个文件；体积由 hf-mirror HEAD 取得，合计约
  **145.51 GiB**，当时未下载：

  | 缺失文件 | GiB | 影响 |
  | --- | ---: | --- |
  | `qwen3vl_32b_minimax_h3_bf16.safetensors` | 47.97 | H3 Image BF16 T2I/edit |
  | `minimax_h3_image_pruned_bf16.safetensors` | 37.47 | H3 Image BF16 T2I/edit |
  | `qwen3.5_9b_bf16.safetensors` | 17.98 | H3 Image BF16 T2I/edit |
  | `qwen_image_2.1_bf16.safetensors` | 13.25 | Qwen BF16 T2I/edit |
  | `qwen_image_2.1_turbo_bf16.safetensors` | 13.25 | Qwen Turbo BF16 T2I/edit |
  | `qwen3.5_9b_qwen_image_2.1_pe_t2i.int8_convrot.safetensors` | 8.82 | 4 个 Qwen T2I |
  | `qwen_image_2.1_turbo_int8_convrot.safetensors` | 6.76 | 2 个 Qwen Turbo int8 |

  若只补齐 int8 Qwen 的两个文件，约 **15.58 GiB**，可让标准/Turbo int8 的 T2I/edit 共 4 项
  具备全部远端 loader 模型；BF16 与 H3 Image BF16 仍缺。上述是模型存在性核对，不是采样验证。
  两个 int8 文件的官方 SHA-256 分别为：
  `8144a0182964aa8403ad6dbc011db837304167d235161b9aabaa8532e967314c`（7,256,787,829 B）和
  `9182abae56fe05459840a86d22abd21f972061c92fce032630af680c8c5178d3`（9,471,072,252 B）。
  HF 镜像当时返回 429，改用官方目录给出的 ModelScope `Comfy-Org/Qwen-Image-2.1`；
  仍按上述官方哈希验收，不能只信文件名或 CDN 路径。随后按用户选择只补这两个 int8 文件，
  二者的实际下载字节数与 SHA-256 均同上，校验通过后才移入
  `C:\Users\Lenovo\ComfyUI-Shared\models\{diffusion_models,text_encoders}`；
  8000/8001/8002 均立即识别。逐实例复核 13 项的全部 `modelDependencies` 后，
  **7 项在三台都齐全**：Music 3、Qwen int8 标准/Turbo 的 T2I/edit、H3 Image int8 T2I/edit。
  剩余 **6 个 BF16 变体**只缺前 5 个 BF16 文件，约 **129.93 GiB**；两个 int8 文件已不在缺口。
  这仍是模型存在性结论，未发起图片或音频采样。
- 2026-12-28 获明确授权后验证 internal direct run：先对
  `user:ZGVzaWduLWgzLWZ1bGwtdDJ2LXJlbW90ZS5qc29u` 做 `/workflows/preflight`，返回
  `ready=true / issues=[] / source_sha256=cdf25d49…`，默认 16:9、5 s、0.4 MP。随后只 POST 一次
  `/api/internal/sessions/{runtimeSessionId}/run-comfyui-workflow`，body 为
  `{workflow_id, expected_source_sha256, count:1}`，返回 HTTP 200 `status=queued`，
  `prompt_id=e6234644-91af-4125-81cc-cabdb173c36b`，新节点
  `plugin-4b9845ba-6aa6-4539-b3e5-a88d67062793`。`delivered=false` 仅表示未走 renderer 投递。
  18188 日志只有一次 `POST /prompt`，上游为 `10.203.3.52:8001`；约 105 s 后远端
  `status_str=success`，history 节点 92 输出
  `design-h3-full-t2v-remote_00001_.mp4`。gateway 经一次 `/view` 下载并把 run 置为
  `completed`，物化到项目 `store/ver_b3b68b2608a9.mp4`（1,768,248 B，864×480，24 fps，
  H.264 + AAC，5.167 s），v3 document revision 22 出现对应视频节点。
  注意：`runtimeSessionId` 在该路径只作非空台账关联，不校验 opencode session；若从
  `HILO_COMFYUI_HOST_SESSION` 取值，必须解析其中 JSON 的 `id`，**不能把整个含 secret 的值放进
  URL**。这次没有验证 I2V/R2V，当时也没有修复画布卡片箭头的打开/运行链。
- 2026-12-28 复验画布入口：`/open(open_editor=true)` 90 s 等待 loaded 超时；随后一次获授权的
  箭头点击在 `generation.start` 遇到 `CANVAS_V3_REVISION_CONFLICT`，没有进入 workflow `/run`
  或 Design `POST /prompt`。但此前 `/open` 创建的同一节点后来完成资源加载并在 12:11:01Z 回 ack，
  因此“v3 完全没有 `pluginOpenRequest` 消费者”的旧结论过强，已降级为待排除延迟挂载、视口和
  renderer session 问题。
- 重载项目后又获授权进行了一次干净箭头复验：`generation.start` 成功提交并使 canvas
  rev 17→18，未再出现 409；任务 `tsk_66fdc1a10f88` 却在 `backend.begin` 失败，
  报 `LOCAL_MODEL_PREPARATION_FAILED` / `端口 18188 被其他程序占用`，没有到达
  workflow `/run`、插件 ack 或 Design `POST /prompt`。gateway 的 `/system_stats`
  探测超时为 10 s；proxy 随后记录两次 broken pipe，而稍后同一接口 200 且 argv 正确。
  只读采样又在 Mac 直连 8000 时测得 `/system_stats` 17–23 s，证实上游路径本身有抖动；
  代理对该接口无缓存/换实例且 upstream 超时 300 s，而 gateway 只等 10 s。SSH 22 超时，
  尚未区分远端 stats 采集与网络问题。已在工作区实现 5 s stats 缓存、stale 立即返回 +
  单飞后台刷新、冷启动并发首成功及磁盘恢复；Design 14/14，其余 6 个测试文件与 doctor
  通过，但最终 guardian 两次在真实 keep-alive stats 检查失败（此前完整一轮曾通过）。
  已通过 `design-down/up` 部署到 PID 10346，stats 约 12 ms 返回；部署后未再点击。
  继续验证旧的 `pluginOpenRequest → enter` 假设仍需新的一次性点击授权。详见
  本文 §2。
- 若 18188 未监听，Design 会从「无法访问」转到约 0.83 GB 的后端下载/更新提示；这不是下载授权，
  不要点「立即更新」，先恢复代理并确认 `design-status` 的 argv/base-directory 与状态文件。

### 1.7 决策现状

| # | 问题 | 现状 | 建议 |
| --- | --- | --- | --- |
| 1 | 验收边界是 L1 还是必须到 L2 | L1/L2 已完成 28 个官方 installs、派生图冻结与 26 个唯一依赖预检；真实 fal LoRA 已同时部署到远端共享目录和 Mac 桌面检查根，最终 28 项全部 installed/selectable/ready、桌面依赖缺失为 0。补入两个 Qwen int8 权重后仍有 6 个 BF16 变体缺远端权重，不能凭 ready 认定可生成。一次 T2V internal direct run 已验证 `/prompt`、远端 success、`/view`、MP4 物化与 v3 视频节点回流。早期画布卡片两次 `/run` 未到 `/prompt`；复验出现过 409 revision conflict 和延迟 ack；干净点击已通过 generation.start，却又在 backend.begin 因就绪探测失败/18188 占用终止，尚未到 workflow `/run`，`pluginOpenRequest` 无消费点仍为 INCONCLUSIVE | 自动化可走 `runForRuntimeSession` 直达编译/排队，但仍是真实生成入口，必须逐次获授权；若干净复现仍断在该事件，再考虑在 v3 适配层接通 `pluginOpenRequest → enter`。I2V/R2V/LoRA 与新增图片/音频尚未做生成验证，不要把 readiness 当生成成功 |
| 2 | 反代代码放哪 | **已定并落地** `runtime/design_proxy.py`，独立于 8188 TCP 转发与 LibTV shim；复用 shim 的 JSONL 事件格式 | 不引入 FastAPI/任务台账，不复用 8787 云协议转换 |
| 3 | 插件 `ensureEnv("comfyui")` 是否允许自动建空 venv | 该插件无 `requirements.txt`，通常只建 venv；未实测 | 允许 Design 自建；若它联网装依赖失败，再单独预置，不修改 gateway |
| 4 | 18188 常驻方式与端口冲突 | `ctl design-up` 已实现；端口被非本方后端占用时拒绝启动，`design-status` 可只读核查 | 长期常驻仍需人在终端执行；未新增 LaunchAgent |
| 5 | 多实例策略 | 首版采用轮询 + `prompt_id/client_id/filename` 内存亲和；后续已增加 `router-routes.json` 持久化与重启恢复（见 `MINIMAX-DESIGN.md` §2），不做 VRAM 选路 | 单 client 边界可用；多 client 队列聚合留到真出现需求时 |

---

## 2. 现场调试：design-session-binding

> 原 `debug-design-session-binding.md` 全文并入（12-28），标题整体降一级；状态与证据路径保持原文。
> 后续复验直接追加在本章，不再另开文件。

- **Status**: [WONTFIX-UPSTREAM]（`backend.begin` 已解；`/run` 已确证断在 4.0.25 renderer 漏接
  `openPlugin`，不是 18188 反代；2026-12-31 用户决定不修改第三方前端）
- **progress_status**: root-cause-confirmed-renderer-ignores-openPlugin（2026-12-31；可用入口见文末）
- **proxy 形态**: LaunchAgent `com.libtv.design-proxy` 常驻（2026-12-29 16:32 起；pid 链
  7832 → 53183 → 53286 → 53496 → 72255，17:2x 现值）
- **Issue**: Design 4.0.24 workspace gateway 的 ComfyUI `/run` 两次均 `delivered=true` 并创建节点草稿，但 90 秒后等待队列超时；可见 resource_v3 画布未打开 ComfyUI 编辑器，18188 未收到新 `/prompt`。
- **Evidence Source**: gateway 日志、asar 静态调用链、ComfyUI `hub-bootstrap.js`、canvas SQLite（只读）、既有 18188/远端观察。
- **Evidence Dir**: `/tmp/libtv-design-debug/design-session-binding`
- **NDJSON**: `/tmp/libtv-design-debug/design-session-binding/trae-debug-log-design-session-binding.ndjson`
- **Env**: `/tmp/libtv-design-debug/design-session-binding/design-session-binding.env`

### 2026-12-28 复验修正

旧记录的 B/C/E 只代表当时两次 `/run`。新的复验不能继续把“v3 无消费点”当作已闭合根因：

1. 12:01Z 对轻量 T2V 调用 `/open`（`open_editor=true`），request id
   `b92d3f51-cc5c-4140-b325-c6608abd8d18`，node id
   `plugin-6f1eea7c-4770-4548-b5ee-e8a3e2dcf5ae`；90.19 s 后仍返回
   `Timed out waiting for ComfyUI to load workflow`。
2. 12:09:59Z，经用户明确授权只点击一次当前白猫卡片箭头。网关先记录
   `generation.start[727e177c-c512-4eac-804b-6cdac38a0fc5]`，但 canvas command
   `0c42316c-1506-45d1-b5d0-d74fd9c911e1` 返回 409
   `CANVAS_V3_REVISION_CONFLICT`；没有出现 workflow `/run`，18188 也没有新的
   `POST /prompt`。这次点击受到此前 `/open` 新建草稿节点及画布版本变化的影响，
   不是一次干净的箭头 `/run` 复现。
3. 同一 `plugin-6f1eea7c…` 节点在 12:09:59Z 读取 plugin-state，12:10:01Z 开始加载
   ComfyUI 资源，12:11:01Z 出现 plugin-state PUT 和 commands ack。即编辑器在网关
   90 s 超时之后确实被挂载/加载过；不能再断言请求永远没有消费者，延迟挂载、视口
   或 renderer session 仍需区分。
4. 随后 8001 的 running 是 LibTV 橘猫任务
   `93714042-e34a-4869-819b-e5a862b16308`，shim 路由表有记录，与本次 Design 白猫
   点击无关，未对它做任何操作。

**B 保持 INCONCLUSIVE**；下文根因与补丁建议保留为历史证据。

#### 干净画布箭头复验（第二次明确授权）

用户选择“重载并再点一次”后，12:22Z 用 `Cmd+R` 重载项目。重载后 SQLite document
为 revision 17、仅一个 composition，其 `draft` 保留白猫提示词和
`comfyui-workflow:template:bWluaW1heF9oM19pbnQ4X3Qydg`。双击视频只打开媒体查看器，
关闭查看器后原生成卡片及箭头重新可见；没有删除节点或再次调用 `/open`。

12:24:10Z 的唯一一次箭头点击得到以下结果：

1. `POST /api/v3/canvas/commands` request `17b472ea-a6e1-47fd-af01-d23a5b8300d0`
   成功，`generation.start[727e177c-c512-4eac-804b-6cdac38a0fc5]` 于
   rev 17→18 committed；随后 canvas.patch rev 18→19。**409 已消失，箭头到画布命令
   的入口是通的。**
2. 新任务 `tsk_66fdc1a10f88` 进入 `LocalModelProviderService`，但在
   `phase=backend.begin` 等待约 23 s 后失败：
   `LOCAL_MODEL_PREPARATION_FAILED`，最终用户可见错误为
   `端口 18188 被其他程序占用，请释放后重试`。
3. 监控 110 s，未出现 workflow `/run`、插件 queued ack 或 Design proxy
   `POST /prompt`。因此这次没有产生新的 Design GPU 任务，也没有验证到旧的
   `pluginOpenRequest → enter` 断点；请求在更早的本地后端准备阶段已被拦下。
4. gateway 的 `probe()` 对 `/system_stats` 使用 10 s 超时，失败后会调用
   `hub/start-backend.py`；该脚本发现 18188 被我方 PID 16452 占用便报上述错误。
   proxy 在 12:24:52Z、12:24:59Z 记录两次 `/system_stats` broken pipe，
   12:26Z 又返回 200，且 `system.argv` 含正确的
   `--base-directory /Users/szd/.hub/plugin-data/comfyui/userdata`。
   **当前最窄判断是就绪探测超时/失败触发启动脚本；不是 argv fingerprint 错误。**

随后只读采样进一步确认了上游抖动：

- 当前路由有 `design-verify → 8000` 和 `87c554b4… → 8001` 两个 client；最后一次
  WS 在 12:18:38Z 落到 8000，无 `clientId` 的 gateway 探测沿用 `last=8000`。
  运行进程虽早于 cb97390，但新旧 `Router.choose` 相同。
- 代理对 upstream 的超时是 300 s，`/system_stats` 不缓存、不换实例；gateway 只等
  10 s，因此该路径没有抗抖动余量。
- 12:33Z 默认代理请求超过 12 s，8001 同接口为 8.55 s；8000/8001 的 `/queue`
  均为 0 running、0 pending。
- 从 Mac 绕过代理直连 8000，两次 `/system_stats` 分别为 **23.41 s、17.37 s**；
  同一轮代理请求先超过 12 s，下一次为 0.29 s。早些时候三台直连又都只需
  0.49–0.67 s。故慢响应可在 Mac→8000 直连路径复现，不是 Design proxy 独有。
- SSH 22 端口随后超时，未能取得 Windows 本机回环耗时；**尚未区分 ComfyUI stats
  采集慢与网络传输/丢包**，也不能归因于 GPU 队列排队。

下一步可选：在 Design proxy 为 `/system_stats` 增加短 TTL/最后成功缓存或探测快速
实例，使 gateway 的 10 s 就绪检查不被单次上游抖动拖住；同时另查远端 stats/网络。
修复后需重新获得一次点击授权，才能验证 retry/箭头之后的 `/run`、ack 与 `/prompt`。
本次没有进行第二次点击。

#### 代理抗抖动实现与部署

`design_proxy.py` 新增 `SystemStatsCache`：TTL 5 s；stale 响应立即返回并只允许一个
后台刷新；冷启动并发请求所有 upstream，8 s 内采用首个成功结果。缓存保存 argv 重写后的
body，并原子持久化到 `~/.hub/plugin-data/comfyui/system-stats-cache.json`，重启后直接
提供最后成功结果。普通请求与亲和逻辑不变。

部署时还发现 `design-up` 的 `nohup … &` 会被 Shell 进程组回收，已改为复用
`spawn_detached()`；启动后的 stats 等待改为最多 15 s 轮询。首次冷启动恰好三台 stats
都超过 8 s，因此从 12:26 的真实成功响应恢复了一份缓存并校验 base-directory，随后重启。
当前 PID 10346 以独立会话存活，`design-status.responding=true`，两次 stats 均约
0.012 s 返回，事件为 `statsCache=stale`。

验证：Design **14/14**；backfill 9、generate 11、history 9、multi 21、upload 9 均通过，
`ctl doctor` exit 0（仅既有显存 WARN 与本轮之外的 `local-h3/proxy/shim.py` 漂移）。
最终两轮 `test_guardian.py` 均在真实 keep-alive `/system_stats` 检查失败：首次 502、
复测空响应；没有修改 shim，也未把它记为通过。此前 12:43Z 的完整一轮测试曾包含
guardian 通过。**部署后没有再点击画布；继续验证 `/run` 需要新的一次性点击授权。**

### 2026-12-29 复验：18188 上出现两次完整 `/prompt`→`/view`

stats 就绪缓存与 `router-routes.json` 持久化于 07:28/07:45 落地（`60232e1`、`af3784c`），
14:19:58 `design-up` 起 PID 7832（`spawn_detached()` 独立会话），14:22 重启 MiniMax Design
app。以下只依据代理侧证据：`~/.hub/plugin-data/comfyui/design-proxy.jsonl`（当日 00:00Z 起
9191 行，`ts` 为 UTC）与 `router-routes.json`（`savedAt` 14:37）。

| UTC（本地 +8） | 事件链 | 上游 | 产物（`router-routes.names`） |
| --- | --- | --- | --- |
| 06:30:16.897（14:30） | `POST /prompt` 200 → `/history/146e6128-5230-45b8-a31d-d338158a3fd3` 64 次轮询（06:30:17→06:33:06）→ `GET /view` 200（06:33:08） | 8001 | `design-h3-full-t2v-remote_00001_.mp4` → idx 1，跨度 ~2m52s |
| 06:35:59.304（14:35） | `POST /prompt` 200 → `/history/39bf3bca-aca6-4790-aaf4-b29e811714fb` 42 次轮询（06:35:59→06:37:45）→ `GET /view` 200（06:37:48） | 8000 | `Local H3_00001_.mp4` → idx 0，client `tsk_66fdc1a10f88:generate:0:2`，跨度 ~1m49s |

**能判的**：`backend.begin` 这条失效路径已解。第二次提交的 client 是
`tsk_66fdc1a10f88:generate:0:2`，任务号正是 12-28 12:24Z 那次干净箭头点击被
`LOCAL_MODEL_PREPARATION_FAILED` / 「端口 18188 被其他程序占用」拦下的同一个 `tsk_66fdc1a10f88`；
`:generate:0:2` 后缀像是同一任务的 retry 计数。也就是说：请求走到了 Design 自己向 18188 的
`POST /prompt`，远端执行、`/history` 轮询与 `/view` 取回全部齐平，且 `prompt_id`/`filename`
亲和按 `router-routes.json` 落回同一实例（8001 与 8000 各一次，无跨实例串台）。

**不能判的**：这两次的**触发入口未确证**。本轮没有取 gateway 日志、canvas command journal、
`/api/comfyui/commands/{requestId}/ack`，也没查 workflow `/run`；`ws.open` 的 `client` 字段为空，
不能从 WS 反推是画布卡片还是 internal direct run。第一次的产物名与 12-28 internal direct run
同一个 workflow（`design-h3-full-t2v-remote`），因此**至少不能把它记成画布箭头验收**。结论边界：
「`/run` 的 ack 断链」不改为已收口，只是把「卡在 `backend.begin`、到不了 `/prompt`」这一条
具体拦下点判为已解；要动 §1.6 的 L1 行判据，需先在 gateway 侧对上 requestId 与 ack。

**旁证**：当日 warn 只有 `/api/userdata` 与 `/api/userdata/comfy.templates.json` 的 404
（远端没有该 userdata，不影响链路）；12-28 的 101 个 `upstream.error` 全部集中在
12:17–12:47Z 的上游抖动窗口，14:19 之后为 0。`/system_stats` 当日 3758 次全 200，
`statsCache` 以 `stale` 为主、少量 `fresh`，符合 5 s TTL 对上 gateway ~11 s 心跳的节奏。

**共享代价**：两次 run 落在 8000/8001；14:4x `ctl doctor` 测得 8000=1.4/24.0 GB free、
8001=1.1/24.0 GB free（8002=22.5），即 Design 跑过之后残留权重把两条 LibTV 通路的
`vram_free` 排序压低了 —— 与 `LibTV-RESEARCH.md` 既有结论一致（驻留会随新任务换出，别加显存地板）。

#### 16:32 服务化：顺带修掉一个既有 bug

`pgrep -f` 用 POSIX ERE，`(?:a|b)` 不是非捕获组而是**编译失败**
（`pgrep: Cannot compile regular expression … (repetition-operator operand invalid)`），
而 `ctl.py` 的 `pgrep()` 只读 stdout、把 stderr 吞掉 → 判据恒空。Design 线的
`design_proxy_pids()` 因此一直回 `[]`（当时 18188 上明明有 pid 7832）：`design-down` 不知道该让位、
`design-up` 的「已有进程但端口未就绪」闸也失效。通路 2 的 `proxy_pids()` 早已改成
`ps -axo pid=,command=` + argv[1] 完整路径前缀匹配，所以躲过这一发；现在两条线共用 `script_pids()`，
targets = 仓库副本 + `<data-dir>/service/` 副本，且 raw 与 realpath 两种形态都要认
（临时目录在 `ps` 里是 `/var/…`，realpath 会成 `/private/var/…`，只认一种就匹配不上）。

服务化实测：`design-install-service` 先让 7832 让位、同步副本、bootstrap → 18188 就绪校验通过；
`kill` 服务 pid 后 20 s 内 launchd 拉起新 pid、端口恢复应答、进程仍只有一个；往副本里追加一行
→ `doctor` 的「常驻 design 副本 == 工作区」转 WARN → `design-install-service --force` 消除；
`design-up` 在服务已加载时只报「由 LaunchAgent 常驻」，不起第二个进程。`test_design_proxy.py`
由 19 项增至 22 项（plist 指副本不指仓库、副本漂移可判可刷、进程判据覆盖两份副本 + 钉死 pgrep 坑）。

**让位没有打断桌面**（17:07 复检，`design-proxy.jsonl` 窗口 08:30:04Z → 09:07:45Z）：201 条事件
**全 info**，按 pid 分 7832=47 / 53183=4 / 53286=6 / **53496=144**；`start` 与 `stop` 各 3 次，
恰好对应「7832 让位 → 53183 bootstrap」「KeepAlive 试验 kill → 53286 重拉」「副本漂移
--force → 53496」三次交接，没有第 4 次重启，也没有 `upstream.error`/`ws` 失败。144 条里主体是
Design 桌面自己的 `http.request` 轮询 → 换绑 launchd 后客户端自动重连，无需重启 Design。

同一时刻 `design-models status-all`：28 个变体 `mapped / mappingValid / graphMatches /
workflowExists` 全 True，文本视图 28/28 `selectable=True`、28/28 `readiness=ready`，
桌面预检 `configured=True missing=0`、26 个 marker 文件 `state=ours`（与 12-28/12-29 上午一致，
未发生安装漂移）。`design-status --json`：`service={installed:True, loaded:True, drift:[],
dir:~/.hub/plugin-data/comfyui/service, note:"已加载 pid 53496"}`、`pids:[53496]`、
`port=18188 responding=true`。`ctl doctor` exit 0，两条 Design 检查均 ✅。

**这轮的门禁台账**（`H3_LOG_DIR=/tmp/h3_test_logs`，16:5x 复跑）：`test_backfill_invariants` 12 ·
`test_design_proxy` **22** · `test_generate` 19 · `test_history_contract` 9 ·
`test_multi_upstream_routing` 28 · `test_upload_contract` 9 全绿，`test_guardian` 走真远端通过；
`ctl smoke --since 20h` ✅ 0 提醒（心跳×160、backfilled 峰值=1、成片同 sha 回流）。

#### 17:1x Design 客户端要升级：先钉基线、再加闸

**基线**（`vendor/design-4.0.24/`，`vendor/` 已 gitignore；同内容还有一份
`/tmp/design-baseline-20261229/`，重启会没）：`SHA256SUMS` 9 行 —— app 侧
`backend-bundle.json` 4734 B（后端 `0.1.15 / build-20261113085225`、tarball 15 个文件 sha、
889 MB / installedBytes 1.86 GB、`launchArgs=['--enable-manager']`）、`app-version.txt`
（客户端 `CFBundleShortVersionString 4.0.24` / `CFBundleVersion 4.0.24.187`）、
`plugin-dir-listing.txt`；状态根五件 `backend_current.json` 199 B（directory hash `bgfUJoQ`）、
`backend-state.json`、`featured-workflow-installs.json` 312 KB（28 条 pins 的现值）、
`model-paths.json`、`router-routes.json`。

**这轮加的判据**（都是只读，不改运行体）：`doctor` 与 `design-status` 的
「Design 安装态 == app bundle」比对 `bundle=(version, target, buildId)` 与状态根
`backend/current.json` 的三元组；判据刻意复刻 `prepare_state()` 的拒绝闸（比 manifest 的
**target 键**，不是 bundle 内层的 `target` 字段），两边必须同判。`design-status` 另加
`--plugin-dir`，能把三元组从另一份 app 的 `bundled-plugins/comfyui` 里读出来先比一遍。
`design_proxy.py` 绑不上 18188 现在落 `bind_failed` **error** 事件再 `return 1`
（此前只有 stderr + exit 1，在 LaunchAgent 下事件流一片空白，看起来像服务活着）。

**实测**：`test_design_proxy.py` 22 → **26 项**（升级闸门 4 项：漂移时 `doctor` 判漂与
`prepare_state()` 抛 `DesignError("…拒绝覆盖…")` 同时发生；plugin dir 不存在 → `bundle=None`
不抛异常；端口被占 → 事件流里恰好一条 `bind_failed/lvl=error` 且**没有** `start`；
`design-status` 的 `--json` 与文本视图都带漂移且退出码 0 —— 前一条测试抓到了
`do_design_status` 里 `result` 缺 `bundle` 键的 KeyError）。7 套件复跑
12 / **26** / 19 / 9 / 28 / 9 + `test_guardian` 全绿；`doctor` exit 0，三行 Design 检查全 ✅
（常驻 pid 72255、副本无漂移、`0.1.15/darwin-arm64/build-20261113085225（我方预置）`）。
`--force` 重刷副本后 pid 由 53496 变 72255，18188 仍 `responding=true`。

**升级后要做的**（顺序与理由见 `MINIMAX-DESIGN.md` §2「客户端升级时」）：别先开客户端，
先 `design-down --purge-state && design-up` 按新 bundle 重新预置，否则它会去装 889 MB 真后端
抢 18188；然后 `status-all` 看 28 个 graph pin 漂没漂、预检 26 个 marker 有没有新增名字，
再 `design-install-service --force`。这三样都漂的话就是本轮没预料到的工作量，届时补进本节。

#### 17:17:51 客户端实际升到 4.0.25：后端身份没动，但「28 个」判不出

`/Applications/MiniMax Design.app` 现为 **4.0.25 / 4.0.25.189**，而我方基线里那份
`hub/backend-bundle.json` 与新包 **`diff` 逐字节一致**（sha `b5044349…`）→ 后端三元组仍是
`0.1.15 / darwin-arm64 / build-20261113085225`，`doctor` 的「Design 安装态 == app bundle」保持
✅，**没有**触发 §2 那条 purge + 重新预置，常驻服务（pid 72255）与 28 条安装态原地不动。
客户端 17:17 起已在跟反代说话：窗口 09:17Z→ 共 214 条事件 —— `/system_stats` 200×114、
`/api/userdata` 200×2、一次性 `/api/features`、`/api/users`、`/api/settings`、`/api/i18n`、
`/api/experiment/models`、`/api/extensions`、`/api/v2/customnode/installed`、
`/api/v2/customnode/import_fail_info_bulk`、`/extensions/civicomfy/js/ui/previewRenderer.js`；
除一条既有的 `/api/userdata` 404 外没有新的失败族。

**「还是不是 28 个官方 template」这个问题，从 app 包里判不出来**（别再拿 token-diff 当证据）：
4.0.25 的 `bundled-plugins/comfyui/hub/` 只有 `backend-bundle.json`、`install-backend.py`、
`start-backend.py` 和 `workflows/minimax-h3-image/{manifest.json + 4 个 workflow}`；manifest 钉
`upstream_template_ref v0.11.105`、`backend_ref 989d93d0d968…`，4 个 file sha
`a82bc4ca… / 6bed6ce5… / fe4d898a… / 4151c2e5…`。另外 24 个（15 视频 + 8 qwen image + 1 音频）
不内嵌：108 MB 的 `app.asar` 里 `"templateId"` / `"id":"image_…"` / `"featuredWorkflow"` 命中 **0**
次，`qwen_image_2_1` 也 0 次 —— **0 命中不代表被删**，4.0.24 同样不内嵌这些 id，asar 里出现的
`minimax_h3_int8_t2v`（20 次）、`official_ir_2k`（130 次）是 mcp-tools 自带的变体清单，
不是桌面注册表。所以本地只能确证「内嵌的 4 个 image 没变」。

我方侧能确证的现值：`featured-workflow-installs.json` 仍 **28 条**；
`design-models status-all` 28/28 `mapped / mappingValid / graphMatches / workflowExists`
（注意这是对我方 pins 的自洽校验，不是对远端注册表的核对）；预检 `configured=True missing=0`。
注册表总数只能等客户端真去拉一次（或跑一次生成）才算确证 —— 届时把新 pins 与本节 diff。

基线改存 **`vendor/design-4.0.25/`**（`app/backend-bundle.json`、`app/workflows/manifest.json`、
`app-version.txt`、状态根 5 件 + `SHA256SUMS` 9 行，348 KB）；`vendor/design-4.0.24/` 是旧 app 的
**唯一留存**（旧包已被升级覆盖），别删。

#### 18:24 拉到注册表 + 18:30 跑通一次：28 个官方 template 没变

**注册表缓存的确切位置**（别再 grep asar，判据在这儿）：
`~/.hub/plugin-data/comfyui/local-models-config-cache-v3.json`（12-29 18:24:06，客户端升级后自己拉的）；
旁边还有一份旧 schema 的 `local-models-config-cache.json`（11-26 15:24，25 条）——
两份就是「升级前 vs 升级后」的天然对照。每条 `models[]` 带
`workflow_id=template:<base64>`（与我方 pins **同一坐标系**）、`template_sha256`、`name`、
`capability_id`、`adapter_id`、`parameter_profile`、`category`、`execution_location`、`enabled`。

**计数**：v3 = **29 条**（15 video + 13 image + 1 audio），第 29 条是
`hub-sd15-text-to-image`「文生图最简（测试）」（`capability_id generate_image:local:sd15-test`、
`template_sha256 ed506059…`、`enabled=true`），但它**11-26 那份里就有**，不是 4.0.25 新增，
而且 4.0.25 的「本地模型」页不展示它（图片类正好 12 张卡 = 4 H3 Image + 8 Qwen，全部「已下载」）。
去掉这条测试模板 → **官方变体仍是 28 个**：15 视频 + 12 图片 + 1 音乐。

**diff**：11-26(25) vs 12-29(29) 按 `workflow_id` 对齐 —— 共有 25 条的
`template_sha256 / name / parameter_profile / capability_id` **逐条一致，0 漂移**；
新增 4 条全是 `image_minimax_h3_image_{t2i,edit}[_bf16]`（`config_revision`
`2026-10-28.3` → `2026-10-28.3+h3_image:2026-11-12.h3-image.2+h3_image_bf16:h3-image-bf16-20261112-v2`，
即 12-12 那批 H3 Image）。我方 28 条 pins **全部**命中注册表，注册表里除 sd15 外也没有我方未 pin 的
→ `MINIMAX-DESIGN.md` §3 的版本表不用动。

**别拿 `template_sha256` 去比 pins 的 `officialSha256`**：只有 15/28（视频族）等于
`sourceSha256`，13 条图像族两边都不等 —— 注册表那个 sha 是 CDN 模板文件本体
（`a82bc4ca…` 正好 == 4.0.25 内嵌 manifest 里 `image_minimax_h3_image_t2i.json` 的 sha），
我方 `officialSha256` 是改造后图的哈希。判漂移要么**注册表 ↔ 注册表**（跨客户端版本），
要么 pins ↔ 安装态（`status-all` 的 `graphMatches`）；拿这两个不同坐标系硬比会得到「28 条全漂」的假结论。

**这次生成的链**（GUI 全程，18:29:43→18:30:39，跨度 56 s）：本地模型 →「图片生成」筛 →
`Qwen Image 2.1 Turbo－文生图` 的「使用 → 新建创作页并使用」→ 新工作区 URL 钉
`initialComfyUiWorkflowId=template:aW1hZ2VfcXdlbl9pbWFnZV8yXzFfdHVyYm9fdDJp`（= `image_qwen_image_2_1_turbo_t2i`）；
代理侧 `POST /prompt` 200 → **8002**，`prompt_id 4bd099b1-dbaa-4c68-9426-01f5cc50aac8`，
`/history/<id>` 200 轮询 15 次 + `/queue` 交替，`GET /view` 200（18:30:39）。
产物 1024×1024 PNG 1,652,693 B、sha `026f63f83e9193c8…`，落
`~/Movies/Hub/Projects/Qwen Image 2.1 Turbo/assets/0-Local_H3_00002.png` 与 `store/ver_d10f4f37ef05.png`
（**同一 inode、nlink=2**，客户端自己落盘，18188 对 `/view` 只透传；`generated/local-h3-<sha>/` 是空的客户端 staging 目录）。
内容肉眼复核与提示词一致（窗台上的橘色柴犬、暖色逆光）。

**GUI 自动化的实测差异**（跟 LibTV `ctl generate` 不一样，别照搬）：画布区**不导出 AX** ——
输入条、`使用` 弹层、提交按钮都不在 UI 树里，只能 grounding 取点后按 0–1000 归一坐标点；
画布输入条里 **Return 是换行不是提交**（LibTV 恰好相反），18:30 那次点的是输入卡右下角白色 ↑。
19:58 那次 BF16 模板又是另一种布局：提示词是画布上的文本节点，底部居中的 `⊕ / 箭头 / ^ / …`
是**画布工具栏**（点 `(450,960)` 两次只选中工具，没有任何 `/prompt`）；真正提交是先点文本区
再按 **Cmd+Return**，输入卡消失、侧栏变「生成中」。右侧「新建对话」面板是独立的 H3 助手，
别拿它的输入框当画布生成入口。

**28 个 template 的后台权重核对（12-29 只读复跑，脚本 `/tmp/design_model_audit.py`）**：
判据取安装图（`~/.hub/plugin-data/comfyui/userdata/user/default/workflows/design-*-remote.json`，
28 个文件，与 28 条 pins 的 `filename` 一一对应）里 **LiteGraph 的 `widgets_values`** ——
那才是客户端转 API 格式后提交给上游的 loader 名；`properties.models[].name` + HF `url` 是官方
原始 BF16 名和桌面下载元数据，拿它核对会得出「后台全缺」的假结论。三台 `/object_info` 初始各
65 个模型文件、彼此一致（共享目录）。19:47 初跑为 **22/28 齐全、缺 4 文件 ≈81.95 GiB**；
当晚补齐 Qwen 两个 BF16 UNET 后复跑为 **26/28**，再补齐 H3 Image BF16 那一对后为
**28/28 三台齐全**（见下文两处「补齐」）。补齐前最后缺的是：

| 缺失文件 | GiB | 目标目录 | 挡住 |
| --- | --- | --- | --- |
| `minimax_h3_image_pruned_bf16.safetensors` | 37.47 | `diffusion_models` | `design-h3-image-bf16-{t2i,edit}` |
| `qwen3.5_9b_bf16.safetensors` | 17.98 | `text_encoders` | `design-h3-image-bf16-{t2i,edit}` |

`qwen3vl_32b_minimax_h3_bf16.safetensors`（47.97 GiB）12-29 白天已在三台 `/object_info` 可见
（LibTV 自己从 `download.liblib.art/libtv-desktop/h3/model-files/` 拉的，未碰）；
12-28 补的 `qwen3.5_9b_qwen_image_2.1_pe_t2i.int8_convrot`、`qwen_image_2.1_turbo_int8_convrot`
与 `qwen3vl_8b_bf16`、各 VAE、`h3-realism-people` LoRA、Music3 三件套同样在。
`status-all` 的 `ready` 与预检 `missing=0` 只证本机 marker，不证后台有权重 —— 缺权重那几条在 GUI 里
照样可选，点了会在上游报缺模型，不是代理侧问题。存在性核对本身不是采样验证。

**补齐 #3/#4（12-29 晚，授权后）**：下载通路实测 Mac→hf-mirror 0.74 MB/s、Mac→远端 scp
1.36 MB/s、远端→hf-mirror 4.8 KB/s，而**远端→ModelScope 31.4 MB/s**，故直接在 Windows 远端下：

```
curl -fL -C - --retry 6 --retry-delay 5 --retry-all-errors -m 3600 \
  -o qwen_image_2.1_bf16.safetensors -w @cfmt.txt \
  https://modelscope.cn/models/Comfy-Org/Qwen-Image-2.1/resolve/master/diffusion_models/qwen_image_2.1_bf16.safetensors
```

`qwen_image_2.1_{,turbo_}bf16.safetensors` 各 **14,230,280,616 B**；certutil SHA256 分别为
`89f4158d066cc33906a199fca85634f766892dd78f49b6698dabf187ac86c4bc`（473 s @30.1 MB/s）与
`8b74237a7f505773e2c66726fa696444b4c704585c93a347cff9044937f7914a`，均与安装图 url 钉的
revision `a8342359c61979b06a8dafb1a47991fe1f30e994` 官方 lfs oid 逐字节一致。确认目标不存在后
`move /y` 进 `C:\Users\Lenovo\ComfyUI-Shared\models\diffusion_models\`，**三台无需重启**即从
65→67 条可见。两条 Windows 坑：`dir` 对正在写入的文件可能显示 0 字节（句柄未关不更新目录项），
别据此判 curl 僵死，以 `-w` 的 `got=/speed=` 为准；经 ssh→cmd 时 `curl -w "%{http_code}"` 的
`%{...}` 会被吞，`-w` 格式写进 `cfmt.txt` 再用 `@cfmt.txt`。

**BF16 T2I 真跑（12-29 19:58–19:59，`image_qwen_image_2_1_t2i_bf16`）**：新建设计项目
`Qwen Image 2.1 满血版（B`，提示词 `A red fox sitting on a wooden windowsill, soft morning light,
shallow depth of field, photorealistic`，Cmd+Return 提交。代理事件：
`2026-12-29T11:58:22.266Z POST /prompt 200 → 10.203.3.52:8001`，
`prompt_id 518541fe-f18b-47d6-a924-1ad4a64f942c`，`client_id/hub_task_id = tsk_e3cd24e2d46c`；
`/history/<id>` 轮询至 success，`11:59:40.919Z GET /view 200 → 8001`，从提交到 `/view` 约 **79 s**。
上游图 15 节点，loader 确为 `UNETLoader=qwen_image_2.1_bf16.safetensors`、
`CLIPLoader=qwen3vl_8b_bf16.safetensors`、`VAELoader=qwen_image_2.1_vae_bf16.safetensors`，
外加 PE 文本编码器 `qwen3.5_9b_qwen_image_2.1_pe_t2i.int8_convrot.safetensors`；
KSampler `seed=656986685824273, steps=25, cfg=1.0, euler/simple, denoise=1.0`。
产物 `Local H3_00003.png` 1024×1024、**1,718,166 B**，sha256
`cb6614fa14805b3e4700972add926f3ad2f2b9704664b733a1c6523ab1abadda`；
本机 `assets/0-Local_H3_00003.png` 与 `store/ver_7a501cf852f1.png` 同 inode（nlink=2）、同 sha，
画布正常显示。期间 3 条 `upstream.error ... Broken pipe`（11:59:31–36Z）是客户端中断轮询连接，
随后 `/view` 与落盘均成功，不影响判定。这是 BF16 权重的第一次采样验证；同批 turbo 文件已校验、
三台可见，但 turbo 模板尚未单独跑。

**补齐 H3 Image BF16 那一对（12-29 22:15–22:51，授权后）**：先按安装图定位 loader 与目录 ——
`UNETLoader=minimax_h3_image_pruned_bf16.safetensors`（`diffusion_models`）、
`CLIPLoader=qwen3.5_9b_bf16.safetensors`（`text_encoders`，`minimax` 类型）；两图还共用
`CLIPLoader=qwen3vl_32b_minimax_h3_bf16.safetensors` 与 `VAELoader=minimax_h3_image_vae_fp16.safetensors`，
那两个后台早有。钉 revision 的官方元数据走 `hf-mirror.com/api/models/<repo>/revision/<rev>?blobs=true`
（`huggingface.co` 从本机仍超时，不带 `blobs=true` 时 `lfs` 回 `null`）：
`Comfy-Org/MiniMax-H3-Image@0bb149f51e3156ed4b90dd45d5620346bfe1df8f` → 40,234,657,162 B /
`a767f5325db019588b3491a93d80288d336c826a7aeb87bec67675e554367222`；
`Comfy-Org/Qwen3.5@a3f61d217d07c6936174625ce5d06e6079e9393e` → 19,306,312,328 B /
`7e6e9f08d598f829cb940e60ac0c698e1f1c27a47daffd7e598cd78c78b4cc53`。ModelScope 上同名 blob 的
`Sha256`/`Size` 与之一致，故仍走远端直下：两个分别 **1343 s @29.96 MB/s**、**641 s @30.14 MB/s**，
certutil SHA256 与官方 lfs oid **逐字节相等**。各自确认目标不存在后 `move /y` 进
`ComfyUI-Shared\models\diffusion_models\` 与 `…\models\text_encoders\`，**三台无需重启**即能看到
（`/object_info` 递归扫字符串：三台都命中两个新文件名）。复跑审计 → **齐全 28 / 有缺 0**。
C: 盘从 191.7 GB 降到 **130.7 GB free**，这条线到此已把 28 条模板的权重全部铺开；
但 `design-h3-image-bf16-{t2i,edit}` 仍只有存在性证据，没跑过采样 —— 那是 40 GB UNET +
32B CLIP + 9B PE 的组合，单张 4090 上能不能跑、跑多慢都未知。

**非新问题的噪声**：生成窗口里 7 条 `/api/view` broken pipe 与 2 条
`/api/global_subgraphs/<hash>` 超时**都不是 4.0.25 引入** —— 前者首现 12-28 06:00:55Z、
后者首现 12-28 08:43:22Z，来自内嵌 ComfyUI webview（origin `wi-…-g1.hilo.localhost:8003`）；
run 结束后还有一条 `/history/<id>` 超时，产物已在 56 s 前交付，不影响判定。

### Reproduction Steps
1. 保持 18188 Design proxy、8003 workspace gateway 和 `design-h3-i2v工作流` 打开。
2. 对 H3 local workflow `user:ZGVzaWduLWgzLWkydi1yZW1vdGUuanNvbg` 调用 `POST /api/comfyui/workflows/{id}/run`，body `{"target":"new"}`，带 workspace claim/instance/generation 头。
3. 观察 gateway 响应、canvas command journal、可见画布、18188 `/prompt` 和远端 queue/history。
4. 本轮只分析既有两次请求，没有再次提交生成，也没有调用 `/open` 或写入 WS 命令。

### Hypotheses & Verification
| ID | Hypothesis | Conclusion | Evidence |
|----|------------|------------|----------|
| A | 命令广播到隐藏/陈旧 renderer，当前可见会话未收到 | **INCONCLUSIVE；“未定向”已确认** | 两次均无 `session_id`；`runForWorkspace()` 固定 `dispatch(void 0, ...)`，广播给所有 OPEN client。`delivered=true` 不证明可见会话收到；未取得当前可见 `uiSessionId`，不能断言投错会话。 |
| B | resource_v3 不处理 legacy `canvas_focus/pluginOpenRequest` | **INCONCLUSIVE（复验降级；以下为当时静态证据）** | gateway 只发 `canvas_focus` 和 `pluginOpenRequest`；legacy focus 仅消费节点/镜头/选择字段，v3 无 `onCanvasFocus/pluginOpenRequest` 消费点。没有代码把该请求转成 viewer store 的 `enter(nodeId, request, presentation)`。 |
| C | 节点写入 `default` canvas，与另一个画布文档不一致 | **REJECTED（“写错文档”版本）** | 唯一 v3 `document` id=1、canvasId=`default`；两个插件节点均在其中，三个 composition 均 active，`hidden=false`。这不能排除视口/当前 composition 的可见性问题，但不是另一张 canvas 文档。 |
| D | UI 收到命令但 ComfyUI 插件运行时加载失败 | **INCONCLUSIVE；无证据支持** | 两个命令 UUID 均无 ack，最后一次 iframe `index.html` 加载早于两次尝试。更早的手工加载产生过插件 ack，因此不能归因于全局插件运行时损坏；当前命令根本没有走到可确认的 bootstrap 阶段。 |
| E | gateway 等待条件与实际 prompt/request 事件错配 | **REJECTED** | 没有对应 ack、没有新 `POST /prompt`，远端 queue/history 也没有新 prompt；不是“已排队但关联错 requestId”。 |

### Log Evidence
- 请求与超时：gateway log 第 22096/22219 行（07:57:45Z → 07:59:15Z，90197ms），第 22707/22899 行（08:03:50Z → 08:05:20Z，90134ms）。
- 命令：`4c8295a7-24a2-44d9-9fb6-b57702ee0fe3` / `plugin-0c252d85-16b7-4ac4-8fec-80e19c18e973`；`c984b16e-e96c-4b92-ab6c-adcc88d617f6` / `plugin-eed47ff4-c38f-43b8-aea0-4f783d67270f`。两者均无 `/api/comfyui/commands/{requestId}/ack`。
- 最后一次 `/api/plugins/comfyui/static/index.html`：06:39:13.973Z，早于两次失败尝试。
- 结构化观察已写入 NDJSON 的 5 条事件（A-E，runId=`pre-fix`）。
- 原始响应：`/tmp/h3-text-only-submission-workspace.json`、`/tmp/h3-text-only-submission-workspace-2.json`。

### Verification Conclusion
根因不是远端模型或 `/prompt` 关联，而是 workspace `/run` 的 UI 命令投递/编辑器打开契约在当前 `resource_v3` 画布中断链：

1. 未传 `session_id` 时只广播，不能定向到可见 UI；即使补正确 `session_id`，也只解决“谁收到 focus”。
2. `canvas_focus` 的 `pluginOpenRequest` 没有被现有 focus handler 转成插件编辑器打开请求；v3 没有对应订阅。
3. 因此 iframe 不会取得 `hubWorkflowRequestId`，不会加载并排队 workflow，也不会回 `queued`，gateway 等待 90 秒后超时。

最小应用修补点：在 v3/workspace 适配层消费 `pluginOpenRequest`，调用 viewer fullscreen store 的 `enter(nodeId, request, presentation)`，并确保 request 被编码为 iframe 的 `hubWorkflowRequestId/hubWorkflowCommand`。

最小自动化绕行：改用 `POST /api/internal/sessions/{runtimeSessionId}/run-comfyui-workflow`。`runForRuntimeSession()` 直接编译、`queueExecutableSnapshot()` 并登记 agent batch，不经过 `dispatch()` 或 renderer ack；已有 `source_node_id` 可绕过 Agent-enabled 检查。该入口会真实排队生成，未获授权不得调用。

### Final Evidence Gate
- **Evidence Sources**: gateway 运行日志 + 两次响应 + 只读 SQLite + asar/bundled-plugin 静态代码 + 既有 18188/远端观察。
- **progress_status**: root-cause-located
- **Hypothesis Conclusions**（原始门禁）: A 部分确认但投错会话未证实；B 当时记为 CONFIRMED；C/E REJECTED；D INCONCLUSIVE。**B 已在 §2026-12-28 复验修正中降级为 INCONCLUSIVE；最终定性以顶部状态与 §2 末节（12-31）为准。**
- **Post-fix Verification**: 未做。没有修改第三方 app 或业务代码，也没有再次生成。
- **Cleanup**: 临时 Debug Server（pid 52414）已停止；证据文件保留，未删除节点、workflow 或其他用户文件。

---

### 2026-12-31：`[帧]`/`[账]` 接线时的三处现场调试

判据与契约在 `MINIMAX-DESIGN.md` §2，这里只记账与踩坑过程（合成上游 `tests/test_design_proxy.py:FrameUpstream`，
六帧同一个 chunk 到达；不是真跑，真跑仍未做）。

1. **同块帧互相顶掉**：`shim._ws_note()` 每种帧在一个块里只留最后一帧 —— 别的 job 的 `progress`/`executing` 排在
   我们那帧后面，就把它整个顶掉（现象：台账 `generation.finish` 有，但 `remote.progress`/`remote.status`/
   `remote.executing` **一条都没有**、`samples`/`node` 空）。修法 = 归属过滤挪到选帧阶段 + 逐帧 `on_frame` 回调
   （不受节流与去重影响）+ `st["shadow_node"]`（带节点那帧的节点名记下来，`node:null` 才不会被当「没头没尾」丢掉）。
2. **收线不等于归属结束**：`_gen_finish` 把 prompt_id 从 `GEN_ACTIVE` 弹出后，同一块里紧接着的 `status` 帧
   （它带着我们的 prompt_id）就被判成别人 job 的 → 少一条 `remote.status`。修法是第二张表 `GEN_ATTR`
   （TTL 600 s、上限 64），归属视图 `_Mine = GEN_ACTIVE ∪ GEN_ATTR`。
3. **记账在响应之后**的竞态：`_handle` 先 `_send_response` 再 `observe_prompt`（观察不许拖慢转发），测试立刻读台账
   → 时而 `FileNotFoundError`、时而断言空列表。单进程逐步 repro 证明写入确实发生，只是读得太早；测试改成
   `_rows(path, want)` / `_evs()` 轮询等待。**别为此把记账挪到转发前。**
4. 共用扫描器泛化后 `stats` 缺省不能写死成 `STATS`（`def` 时绑定的是旧字典，测试会整体换掉它）→ 哨兵对象 + 调用时解析。
   Design 侧必须 `stats=None`，否则两条通路的计数器互相污染。
5. **`[帧]` 的第二条源（同日追加）**：浏览器那条 WS 说断就断（换页/关标签/Design 自己收流），断掉后 ③ 只剩轮询。
   于是 `design_proxy.probe_generation()` 复用泛化后的 `shim._progress_probe(...)`，换口 `h3d-probe-<pid8>`、
   `emit=ev, stats=None, via="design-probe", mine={prompt_id: True}, on_frame=_gen_frame`。
   踩到的坑：探针内部的 `ws.probe_open` 当时仍写死 `ev(...)`（= 通路 1 那份日志），Design 事件流里只有
   `probe_closed` 没有 `probe_open` —— **复用件里每一处落笔都要换 emit**，光换帧那条不够（测试用
   `all(e["src"] == "design")` 锁住）。两条源都收线时台账仍只有一行 `finish`（`GEN_ACTIVE.pop` 在锁里）。
   顺带修措辞：真 `progress` 帧不带节点名，③ 那句会显示成「采样 11/20 @ 」半截话。
6. 部署台账：`ctl build`（shim 部署 + verify_patch 复检 + 自动跑测试）→ `install-service --force` →
   `design-install-service --force`。第一次 design 装服务**打印了同步/写 plist/bootstrap 但服务没挂上**
   （`launchctl list` 里没有该 label、18188 没在听，`design-proxy.err.log` 只有旧手写进程的 KeyboardInterrupt）；
   重跑同一条命令即挂上（pid 8655、`state = running`、18188 LISTEN），随后 `doctor` 0 ERR。
   下次别只看命令的退出码，要 `launchctl print` + `lsof -iTCP:18188` 复核。

### 2026-12-31：真跑两次（图像 + 视频）—— 帧的有无、探针的必要性、`/api/view` 断管

判据在 `MINIMAX-DESIGN.md` §2，这里只记台账与定性过程。

**前提：本机不在那个局域网**（`en0` = 192.168.11.63，到 10.203.3.52 的 RTT 80 ms+）。
所以本节的耗时数字（3.4 s / 373.5 s / 376.9 s）**不作数**；「有没有帧」与延迟无关，那部分有效。
台账里那 2 行 `submit` 是跨网脏样本，**留着并标注**（离 cohort 门槛「同 sig 满 3 次」还差 2 次，不会污染预算）。

| | 第一次（图像） | 第二次（视频） |
| --- | --- | --- |
| prompt_id | `2f58d568-…` | `707833a6-2309-464b-96ad-fd961e81c52c` |
| 上游 | 10.203.3.52:8000 | 10.203.3.52:8002 |
| sig / nodes | `51c5d5222a5b88a5` / 15 | `469bbe24e49a944e` / 28 |
| `ws.probe_open` | ✅ via=design-probe | ✅ via=design-probe（开在跑图那台） |
| `ws.probe_closed` | why=idle bytes=702 frames=5 secs=330.7 | why=idle bytes=0 frames=0 secs=300.3 |
| `remote.*` | 只有 2 条 `status`（queue 1→0） | 只有 1 条 `status`（queue=1） |
| 浏览器 WS 挂在哪 | 8002（图在 8000） | 8001（图在 8002） |
| 产物 | 出片，t+33 s 有 `/view 200` | `橘猫窗台打盹.mp4` 2,705,135 B |

1. **远端执行期间只推 `status`**，不推 `progress`/`executing`。不是归属没匹配上 —— 两次都解析出了 `status`
   （证明 `_WS_MARKS` 里带空格的 `b'"type": "status"'` 能匹配），且字节数只有 702 B / 0 B；
   `on_frame` 在节流与去重之前、`progress` 节流计时器初值为 0（第一帧必发），也排除了「被吃掉」。
   读 `bytes`/`frames` 时注意它们只数 101 之后 recv 循环里的帧，**不含**握手响应尾巴上一起到达的首帧
   —— 那条首帧恰好就是 `remote.status`，所以 `bytes=0` 不等于「一帧都没收到」。
2. **浏览器那条 WS 两次都挂在与图不同的上游** → 隧道旁路结构上收不到我们这次的帧。独立探针是必需件（两次实证）。
3. **`/api/view` 的 11 条 `Broken pipe` 是客户端取消，不是上游故障**。它们挤在提交前后 4.5 s 内，
   其中第一条**早于**提交 0.4 s —— 内嵌前端加载时批量拉预览、重渲染时中断在途下载，与提交无关。
   代码上只可能出在客户端那一侧：`_upstream()` 每个请求新建 `HTTPConnection`（新 socket 上写小请求头不会 EPIPE），
   读上游只会 EOF / `RemoteDisconnected`；`_send_response` 里唯一写 socket 的地方是 `self.wfile`。
   同窗口 160 条 `/api/history`、`/queue`、静态资源全部 200，上游那条链是好的。
   → 不是转发缺陷，是**事件名把客户端断管记成了上游故障**，观察层再照单全收 → 一次成功的生成被判 ERR。
   修法（`client.disconnected`，info）与回归见 `MINIMAX-DESIGN.md` §2。首次出现 12-28 06:00:55Z，
   比探针接线早三天，与本文「18188 上的失败路径」那节记的噪声同源。

### 2026-12-31（同日第二次）：图片再跑一次 —— 第三个样本、`finish` 从未落账、修复未被走到

本机仍不在那个局域网（`en0` = 192.168.11.63，RTT 79.5 ms），耗时数字照旧不作数。

`b4b861a4-086b-4e55-ab25-fc2f858e2c85` · 10.203.3.52:**8001** · sig `3cc96457ff0f75d2` · 18 节点 ·
本地 MiniMax H3 Image 文生图工作流（Agent 自己声明「不调用云端图片模型」）。

| 时刻（UTC） | 事件 |
| --- | --- |
| 02:39:06.839 | `prompt.submitted` 200 |
| 02:39:07.009 | `ws.probe_open` via=design-probe |
| 02:39:07.011 | `remote.status` queue=1 |
| 02:40:15.288 | `remote.status` queue=0 |
| 02:40:19.296 | `/view` 200 → 产物同刻落盘（`橘猫窗台打盹电影感剧照.png`，5,922,354 B） |
| 02:45:15.589 | `ws.probe_closed` why=idle **bytes=594 frames=4** secs=368.7 |

1. **观察层判定 OK**（`snapshot --src design --no-cache --json` → `level=OK`、`fails=[]`），上一轮那种 ERR 没有了。
   但**这一跑没走到新分支**：全程 **0 条 `/api/view`**（画布早已加载完，没有预览风暴）→ 既没有断管也没有
   `client.disconnected`。判定变 OK 有一部分只是因为压根没产生那批噪声；`client.disconnected` 目前
   **只有单测覆盖**。要真验它，得让画布重新加载一批预览缩略图（切走再切回、或新建创作页）时立刻提交。
2. **`generation.finish` 在生产里从未落账**：三次真跑台账共 3 行 `submit`、**0 行 `finish`**。
   与「远端执行期只推 `status`」一致 —— 收线帧 `executing:{node:null}` 根本没来过，所以 ③ 的终点
   一直在走「退回第一个 `/view`」那条回退路。这不是缺陷（回退本就是设计好的），但**别指望台账里有 `finish`**，
   也别把「没有 finish」当成丢事件。
3. 第三个样本再次坐实帧量级：594 B / 4 帧 / 368.7 s（前两次 702 B / 5 帧、0 B / 0 帧）。

### 2026-12-31（第三次）：旧卡片 `/run` 收口 —— 根因是 renderer 漏接 `openPlugin`，决定不改第三方

**结论先行**：旧 `/run` 的 ack 不是被 18188 反代、`backend.begin` 或网络拖死的，而是
**gateway 与 renderer 的协议在 4.0.25 对不上**。gateway 发出的打开请求在 renderer 里没有消费者，
ComfyUI 插件 iframe 因此不会带 `hubWorkflowRequestId` 自动打开，bootstrap 也就不会为这次请求发 ack。
用户已明确选择**不修改 Design 第三方代码**，故状态改为 WONTFIX-UPSTREAM，不再列为我方待修缺陷。

**调用面取证（先纠正「箭头是唯一入口」的旧假设）**：

- 12-29、12-31 两天的 gateway 日志里，`POST /api/comfyui/workflows/{id}/run` 与
  `POST /api/comfyui/commands/{id}/ack` 实际均为 **0**；12-28 出现过的 ack 是
  `plugin-<nodeId>:user:<workflow>:0` 形式，对应**手动打开插件**时 bootstrap 自己的请求 id，
  不是 gateway `dispatch()` 生成、放在 `pendingCommands` 里的 UUID requestId，不能拿来证明 `/run` 已通。
- 12-29 两次成功提交走的是
  `POST /api/internal/sessions/{runtimeSessionId}/run-comfyui-workflow`（`source:"frontend"`），
  随后 `LocalModelProviderService` 完成 dependencies → backend → media → adapt → compile → prompt →
  submit → history → collect；12-31 三次真跑则全部是聊天入口
  （`[handleChatMessage]` + `selectedMediaModels=comfyui-workflow:template:…`）。
  **这些成功都不等于旧卡片 `/run` 成功。**
- 当前 H3 项目 `state.sqlite` rev31 里，旧生成卡仍是 `727e177c-c512-4eac-804b-6cdac38a0fc5`
  （白猫提示词、`tsk_66fdc1a10f88`），但画布上选中其已完成视频时工具条是
  「截帧 / 水印 / 音频分离 / 存为资产」，没有旧的运行箭头；本次 GUI 选中、缩放与跳转只产生
  canvas/content 与资源读取，没有发出 `/run`。另一个仍保留 `plugin-4b9845ba…` 插件节点的
  `design-h3-i2v工作流` 已不在「全部创作」注册表中。GUI 现状进一步说明：**不要把历史卡片的
  `/run` 当成当前普通生成的主路径。**

**静态证据（4.0.25，本次钉版）**：

- `app.asar` sha256 `6898f15d207aeba2e1cfeb569860c6a978621e2d76fd4ebf1b23c53024382a23`；
  `gateway/dist/main.js` sha256
  `35cfd1f61e00a0a0996617827ead9788c61fee89d9e6098cd2ad4a53fe5cb9f2`。
- gateway `ComfyUiWorkflowUseService.dispatch()`：创建 draft node 后生成 UUID `requestId`，向
  renderer 发 `type:"canvas_focus"`，同时带 `openPlugin: openEditor` 与
  `pluginOpenRequest:{requestId,command,workflow,workflowId,target}`；随后把
  `{resolve,timer,endActivity}` 放进 `pendingCommands`，超时 `COMMAND_ACK_TIMEOUT_MS = 9e4`
  （90 s）。`comfyui:run-workflow` 超时文案是
  `Timed out waiting for ComfyUI to queue workflow`，`comfyui:load-workflow` 是
  `Timed out waiting for ComfyUI to load workflow`。
- 解包 `app.asar` 后全量检索 `out/`：**`openPlugin` 0 命中**；`pluginOpenRequest` 只出现在
  `viewer-router-BiToQ31g.js` 与 `connector-reference-rTnwE6-i.js`。前者定义 fullscreen store、
  `usePluginOpenRequest()`，并在 iframe URL 上写 `hubWorkflowRequestId / hubWorkflowCommand /
  hubWorkflowId / hubWorkflowTarget`；后者消费该请求并加载/排队工作流。
  **但没有任何 canvas-focus 处理把 gateway 消息里的 `pluginOpenRequest` 传给这个 store**，
  所以链路断在「消息已到 renderer → 打开动作」之间，而不是插件加载失败。
- 插件侧 `hub-bootstrap.js` 的 ack 实现仍完整：`acknowledgeWorkflow()` POST
  `/api/comfyui/commands/{workflowRequestId}/ack`（L420-436），只有
  `backendReady → loadRequestedWorkflow → apply graph → queueLoadedWorkflow` 成功后才发
  `queued`（带 `prompt_id`）或 `loaded`（L1201-1210），失败也会发 `failed`。
  没有 `hubWorkflowRequestId` 时 `acknowledgeWorkflow()` 直接 resolve，不发请求。
  因此「gateway 收不到 ack」与「iframe 根本没带这次请求自动打开」互为印证。

**边界与后续**：

- 我方 `design_proxy` 只承载 18188 的 HTTP/WS 与安装态伪装，无法替 renderer 补这个打开动作；
  在 proxy 里伪造 ack 也不能让工作流真正加载/排队，故不做。
- 不 patch `app.asar`、不 patch gateway、不伪造成功响应。客户端升级后若要复查，先在新 asar
  里检索 `openPlugin` 是否重新出现并确认它接到了 `HtmlFullscreenStore.enter(nodeId, request)`；
  若上游修复，再用一次干净的 `/run` 对照 gateway requestId、ack、18188 `/prompt` 与 `/view`。
- 当前可用入口仍是：聊天/媒体模型选择入口，以及 agent/internal 的
  `run-comfyui-workflow`；普通模板画布的 Cmd+Return/提交箭头也已多次验证能到 `/prompt`。
  对外不要宣称「旧卡片 `/run` 已修复」，准确说法是**上游缺陷已定位并明确不修**。

### 2026-12-31（第四次）：手动文生图停在 gateway 编译前 —— 60 s 前端初始化超时，TUI 补观测

用户在聊天/媒体模型入口手动提交「一个女孩」（MiniMax H3 Image 文生图），画布显示「本地模型生成失败」。
任务 `tsk_3c05b38477bf`（submission `…:generate:0:1`，capability
`generate_image:local:minimax-h3-image-t2i`）的 gateway 时间线：

| 时刻（UTC） | 事件 |
| --- | --- |
| 05:26:57.309 | `provider.submit.begin` |
| 05:26:58.564 | `comfy.compile.begin`（elapsed 1254 ms） |
| 05:27:59.117 | `comfy.failed`，phase=`compile.begin`，code=`LOCAL_MODEL_PREPARATION_FAILED`，elapsed 61807 ms |
| 05:27:59.156 | `[task] failed … retries=0: ComfyUI 前端初始化超时` |

同期 18188 只有 `/system_stats`、`/api/userdata` 404、global subgraphs/扩展静态资源与 WS，
**没有 POST `/prompt`**，`design-generations.jsonl` 也没有新 `submit`。因此这次没有进入 ③ 远端执行，
不能归因于三张 4090、队列或权重采样；直接原因是 gateway 等待内嵌 ComfyUI 前端初始化/编译超时。
此前成功样本的同段约 10–16 s，重试可能吃到已变暖的前端缓存，但本次未获授权自动重试，未验证该假设。

旧 TUI 只从 proxy 事件找 `/prompt` 与 `/upload/image`，所以纯文生图卡在编译前时 `design_attempt=None`，
并可能把几小时前的最近一次 `/view` 当成「最近一次」。本次在 `ctl.py` 增加 gateway 诊断解析与
`submission_id` 归属：最新任务未交出到 `/prompt` 且没有更新 proxy 提交时，② 显示进行中或失败、
① 边界未知、③④ 等待；若已有更新 `/prompt`，仍以 proxy 四段为准。真实
`snapshot --src design --json` 已显示 `preflight=true`、`task_id=tsk_3c05b38477bf`、
`level=ERR`、`total≈61.85 s` 与上述中文失败原因；判据见 `MINIMAX-DESIGN.md` §2。

### 2026-12-31（第五次）：两个生成重叠提交 —— 旧屏只盯最后一次，改为任务目录与独立归属

用户在前一个任务未结束时又提交了后一个。gateway/proxy 对上的两路是：

| gateway task | prompt_id | upstream | 实测结局 |
| --- | --- | --- | --- |
| `tsk_b362c18b63ab` | `d76e96c0-c404-4b54-9e50-6bc543a3db49` | 8000 | 13:49:49 `provider.status=failed` / `PROVIDER_FAILED`，无 `/view` |
| `tsk_126e12c8a773` | `01e80f81-5517-406e-891b-f533847d7a0e` | 8001 | 13:49:47 accepted，13:50:33 `computed`，随后 1 个 `/view` |

旧四段只有一份「最近一次」状态，因此默认只显示后者；前者的失败不会进入判断。本次把每次
`provider.submit.begin` 与每个 `/prompt` 合成任务目录，以 `provider_task_id == prompt_id` 连接，
默认最新且可用 `[`/`]` 或 `--task` 切换。真实只读复核：默认选中 `01e80f81` /
`tsk_126e12c8a773` 并显示产物已回传；`--task d76e96c0` 选中 `tsk_b362c18b63ab`，
`level=ERR`、主角落 ③、原因为 `PROVIDER_FAILED`，不再落到 ④。`tasks[]` 同时给出另一路的
级别与判断。

两个任务的 upstream 不同，所以这次真实日志没有证明同 upstream 的 `/view` 已串；它暴露的是
**观察层只显示最后一次**。同 upstream 并发由合成双任务回归覆盖：上传、`/history/{pid}`、
带 pid 的错误与 `/view` 隔离，裸 `/history` 和无 id `/view` 在区间重叠时不猜归属；旧任务在
下一次 `/prompt` 后也不能继续吞聚合轮询和通用错误。另从 gateway `computed` 给 ③ 增加终点，
因为这次仍没有 `generation.finish`；**没有证据把缺少 finish 归因于并发**。

`design_proxy.py` 已能从 `/history` 学习文件名到 prompt 的内存映射并给新 `/view` 事件补
`prompt_id`，同名对应多个 prompt 时保持未知。获得用户明确授权后已刷新常驻服务；首次安装命令
受执行沙箱限制未完成 launchd bootstrap，在沙箱外执行同一条 `launchctl bootstrap` 后正常拉起
（pid 82140）。`design-status` 与 `doctor` 均确认服务已加载、18188 响应、运行副本与工作区
`drift=[]`；此后新 `/view` 才带 id，旧日志仍按无 id 规则处理。

### 2026-12-31（第六次）：三个任务确实并行算出，但 `/queue` 随最后一次提交漂移导致前两个被误判丢失

用户在 Design 客户端连续提交三个任务，观察到“上一个还没完，下一个提交后上一个就报错”。
14:42 的 proxy 事件证明 `/prompt` 已分流，并非三实例都堵在一个 client 上：

| 提交时间 | gateway task | prompt_id | upstream | gateway 结果 |
| --- | --- | --- | --- | --- |
| 14:42:31 | `tsk_b362c18b63ab` | `6e2c2297-8eac-41e0-b96e-cfd142c2a407` | 8000 | 14:42:32 failed |
| 14:42:31 | `tsk_64956ac0f245` | `85a1087f-e169-4be8-ae1b-a373ab96d6cf` | 8001 | 14:42:40 failed |
| 14:42:39 | `tsk_b95986611b6b` | `cd97ec89-5edc-41d4-b0ac-3b9cc9cac9d0` | 8002 | 14:43:46 computed |

前两个错误均为 `PROVIDER_FAILED: ComfyUI no longer has this task in its queue or history;
retry to generate again`。但同一时间窗里 `/history/{pid}` 一直精确回到各自原实例；`/queue`
却没有 prompt 身份，随代理的当前上游变化：A 失败前的 `/queue` 全部在 8001；B 在 8001 查询时
曾得到 `provider.status=pending`，C 于 8002 提交后，B 的 `/queue` 也切到 8002，随后失败。

事后直接只读查询原实例：

- 8000 `/history/6e2c2297…`：存在，`status_str=success`、`completed=true`，产物
  `Local H3_00011.png`。
- 8001 `/history/85a1087f…`：存在，`status_str=success`、`completed=true`，产物
  `Local H3_00010.png`。

因此“任务不存在”是**跨实例查询视图造成的误判**，不是 4090 计算失败，也不是 prompt 被代理丢弃。
三台 `/system_stats` 的 `--input-directory` 与 `--output-directory` 均为同一个 Windows 路径
`C:\Users\Lenovo\Documents\ComfyUI\input|output`，所以至少这套部署的素材/产物目录跨进程共享；
各实例 `/queue` 则各自只有本机队列。

另有独立的客户端上限：4.0.25 `gateway/dist/main.js` 中 `LOCAL_TASK_LIMIT=2`，`tryAcquireTask`
对 `resource=local` 使用该值，因此第三个本地任务会在 `GenerationQueueService` 等待。它不能通过
design_proxy 的选路或 `/queue` 聚合改变；若要让单个 Design 客户端同时提交 3 个，只能另行明确
授权评估第三方 gateway 补丁/升级兼容，不能把它与本次“前两个被误判丢失”混为一个问题。
用户明确选择保持 `LOCAL_TASK_LIMIT=2`、不修改第三方。queue 聚合实现后全量测试通过，并重载
Design 服务（launchd pid 522，`drift=[]`）；线上只读 `GET /api/queue` 返回 200，事件为
`upstream=all, queueCache=miss`。下一次真实双任务仍需观察 gateway 是否不再报 `COMFYUI_PROMPT_LOST`。
4.0.25 `gateway/dist/main.js` 的 `LocalComfy...query` 逻辑与日志完全吻合：先 `/history/{id}`，
再检查 `/queue` 两个数组里的 `row[1] === prompt_id`；都没有后复查 history，仍为空即抛
`COMFYUI_PROMPT_LOST`。取消流程也用同一 `/queue` 判断 `pending/queued`。因此代理层返回三台
队列的并集即可保持 gateway 契约，不需要 patch 第三方。

#### 修复后真实并发 + 排队验证（2026-12-31 15:17–15:19，收口）

用户再次连续提交三个任务，确认客户端并发与排队均恢复正常；只读日志与该反馈一致：

| gateway task | prompt_id | upstream | `/prompt` 2xx | `provider.status=computed` |
| --- | --- | --- | --- | --- |
| `tsk_74e99a53cec2` | `de455e56-7869-44e9-acd4-061bc83a5dfd` | 8001 | 15:18:02 | 15:18:49 |
| `tsk_f7123bd7e8dd` | `c4db40b0-4996-49d7-86c6-023a062df441` | 8002 | 15:18:03 | 15:19:05 |
| `tsk_54b1a8ce868c` | `96d2893b-621c-4fa6-9ae5-7eb4d0d87301` | 8000 | 15:18:52 | 15:19:28 |

前两个先占满两个本地槽；第三个的 `provider.submit.begin` 出现在 15:18:50，距第一个
`computed` 约 1 s，随后与仍在执行的第二个重叠，符合 `LOCAL_TASK_LIMIT=2` 的“先排队、再补位”。
三个任务全部 `computed`，15:13:40 重载后未再出现 `COMFYUI_PROMPT_LOST`。同窗口 60 次 `/queue`
全部 HTTP 200，事件均为 `upstream=all`：34 次 cache miss、26 次 cache hit，单飞缓存确实合并了轮询。

TUI 本轮不再改：`[`/`]` 任务切换与 `tasks[]` 已覆盖进入 gateway submit/proxy `/prompt` 的任务。
第三个任务在等待客户端执行槽时尚无上述事件，因此不伪造第二段进度或“正在远端排队”；这一客户端
等待态不属于当前 proxy 证据链，已作为明确边界写入 `MINIMAX-DESIGN.md` §1 与 §2 的任务目录说明。

#### agent 模式三模型同样共享 2 个本地槽（2026-12-31 15:23–15:24）

用户在 agent 模式要求 H3 Image、Qwen Image 2.1、Qwen Image 2.1 Turbo 同时生成。日志中三个任务的
`source=agent`，但节奏仍是先两个、后补位：H3 `tsk_058f418f572d` 15:23:32 begin，Turbo
`tsk_4b845fa95cc0` 15:23:34 begin；Turbo 15:23:56 `computed` 的同一秒，Qwen 2.1
`tsk_8307fafaa7ce` 才 begin。最终三者均 `computed`。

源码确认这不是“每个模型独立 2 槽”：`SharedComputeCapacityAdapter.input()` 对
`subtask.resource==="local"` 或 `BACKEND_COMFYUI_LOCAL` 一律设置 `model:"local-processing"`、
`resource:"local"`，再调用同一个 `GenerationQueueService.tryAcquireTask()`；`LOCAL_TASK_LIMIT=2`
对该组生效。agent 只把 `source` 标成 `agent`，没有绕过容量闸。云端自定义/模型任务仍按 provider
或原 model 分组，不能把这里的结论套到云端额度。

#### 完整可测矩阵：本地素材补传、七组真跑与两类取消（2026-12-31 15:41–16:38）

本轮按用户选定的完整矩阵执行，参考素材只用本轮生成的图片/视频，没有批量读取“安妮的夏天-2”。
验收不只看模板名或 `ready`：每项都核对 gateway task、proxy `/prompt`、history 实际节点与输出，
再核对项目 `store/` 的 sha256 和 `assets/` 物化。

**先修真实阻断：Mac 本地参考图没有自动到远端。** 标准 I2V 首次 task `tsk_2336e9af1c16` 被远端
以 `LoadImage 114` 的 `h3-0f32517c….png` 无效/缺失拒绝（HTTP 400）；该文件在 Mac 的
`<hub-data>/userdata/input` 存在，三台远端当时均 404。随后 `design_proxy.py` 增加 prompt 媒体暂存：
只识别 `LoadImage.image`、`LoadVideo.file/video`、`LoadAudio.audio/file`，拒绝 output/temp、绝对路径和
`..`；在选定上游后逐个 `HEAD /view?type=input`，仅 200 视为存在，缺失才流式 `POST /upload/image`，
成功后记录 input 亲和。它不是三实例全量 fan-out。第一次上传使用长 multipart boundary 时远端稳定 500，
改成 `LibTVH3` + 16 位 hex 的短 boundary 后真实上传成功；只能确认相关性，不能断言远端解析的具体原因。
`test_design_proxy.py` 增至 34 项并全部通过；经用户明确授权后执行 `design-install-service --force`。
后续七次 `/prompt` 前的 `prompt.media` 均按选中上游补传，第二次相同引用可跳过。

成功样本如下。prompt 是 task `input_json.request.prompt` 原文；upstream 是 proxy 实际 POST `/prompt`
的实例，不是事后按模板推测。

1. **BF16 turbo T2I**：`tsk_e3c808dd907f` / `e7fb7bbf-2efa-4ba1-beab-e098ea287054` / 8002。
   prompt：“BF16验收：一个戴红色围巾的女孩，半身像，简洁纯色背景，方形构图。” history 的
   `UNETLoader=qwen_image_2.1_turbo_bf16.safetensors`，不是只看 capability 名称；输出
   `Local H3_00022.png`（1024×1024），项目 `Qwen Image 2.1 Turbo-2` 的
   `store/ver_c3c93d1e28d0.png` 与 `assets/0-Local_H3_00022.png` 均存在。
2. **标准 I2V**：`tsk_2336e9af1c16` / `0e77f7e0-6778-4156-b10b-7e292ea16a02` / 8002。
   prompt：“I2V验收：女孩轻轻微笑并转头看向镜头，红色围巾随微风摆动，镜头缓慢推进，保持人物与背景一致。”
   实际走 `minimax_h3_int8_i2v`，`LoadImage 114=h3-7c51dae4….png` 由本轮补传；输出
   `Local H3_00023_.mp4`，`H3轻量版-首尾帧工作流` 的 store 校验和匹配，assets 为
   `0-Local_H3_00023_.mp4`。
3. **标准 R2V**：`tsk_5a1b4670d38b` / `a3a5b291-d871-493f-b1a7-c15c8ecfaa6a` / 8001。
   prompt：“R2V验收：参考图中的女孩轻轻转身并微笑，红色围巾自然摆动，镜头缓慢推进，保持人物、服装和背景一致。”
   实际走 `minimax_h3_int8_r2v`，参考图 `h3-85b03362….png` 补传成功；输出
   `Local H3_00024_.mp4`，`H3轻量版-多参考工作流` 的 store/assets 物化通过。
4. **fal T2V**：`tsk_9ba322e0e1af` / `9eb9d03b-2c75-48bf-accd-d3a0f35d084e` / 8000。
   prompt：“FalT2V验收：一只白色小鸟掠过平静湖面，翅膀带起细小水花，晨光柔和，镜头跟随小鸟，电影感，音画同步。”
   history 见 `h3-realism-people-t2v-i2v-r2v.safetensors`、strength 1.0；实际 UNET 是
   `minimax_h3_fl2va_pruned_int8_convrot.safetensors`，不能记成 BF16 底座。输出
   `Local H3_00025_.mp4`，`H3满血版-fal LoRA-文生视频工` 的 store/assets 通过。
5. **fal I2V retry**：同一 task `tsk_5885cd81c04e`，首次 pid
   `fd16434b-60fb-47bc-85c0-db7d3d41eaf3`（8002）被 gateway 过早判失败；成功 retry pid
   `53ed39f8-7867-4897-8878-06c5b61532c2` / 8001。
   prompt：“FalI2V验收：参考图中的女孩轻轻微笑，红色围巾随风摆动，镜头缓慢推进，保持人物与背景一致。”
   retry 的 realism LoRA、I2V 入口和 `LoadImage=h3-34241cd8….png` 均在 history；输出
   `Local H3_00027_.mp4`，`H3满血版-fal LoRA-首尾帧工作` 的 store/assets 通过。
6. **fal R2V retry**：同一 task `tsk_e5c82c8697a2`，首次 pid
   `dbc699a9-4c80-4d24-9d8a-71023c9bad33`（8000）同样被过早判失败；成功 retry pid
   `200904e7-9e22-43ae-b858-30aa3adff30b` / 8001。
   prompt：“FalR2V验收：参考图中的女孩轻轻转身微笑，红色围巾自然摆动，镜头缓慢推进，保持人物、服装和背景一致。”
   retry 的 R2V 节点、realism LoRA 和参考图 `h3-342b29d4….png` 均正确；输出
   `Local H3_00029_.mp4`，`H3满血版-fal LoRA-多参考工作` 的 store/assets 通过。
7. **图片＋视频混合素材**：`tsk_ed77b87f3ac8` / `cbedbd87-196d-4b3a-9f8f-98488e09329a` / 8000。
   prompt：“混合素材验收：以第一张图片作为人物形象，参考第二段视频的轻微转身和镜头运动，让女孩保持红围巾与背景一致，动作自然，音画同步。”
   两个引用分别是本轮 BF16 PNG `h3-9aae107c….png` 和标准 I2V MP4
   `h3-ec4c31cc….mp4`，`prompt.media uploaded` 同时包含二者；history 的 `LoadImage` 与
   `LoadVideo` 分别引用它们。输出 `Local H3_00030_.mp4`，项目 `H3轻量版-多参考工作流-2`
   的主输出和随任务保存的参考视频均有 store 文件，主视频与 assets 物化通过。

**fal 首跑误判没有被“retry 成功”抹掉。** 两个首次 prompt 都是 `/prompt` 200，远端继续执行；
约 0.6 s 后 gateway 报 `PROVIDER_FAILED: ComfyUI no longer has this task in its queue or history`，
并记录 `PROVIDER_OUTCOME_UNKNOWN`。gateway 的判定顺序是 history 为空后检查 `/queue`，再复查 history；
代理 `/queue` 已有 0.5 s 缓存和单飞。当时只能说“提交后首次状态读取与 queue/history 快照存在竞争”；
后续逐毫秒归因、孤儿产物核对、WS 定性与工作区修复见本节末 **2026-12-31 后续：fal 首跑误判**。
两次 retry 成功只证明可恢复，不证明首跑误判已修复。

**取消必须走新 task resolve，不是旧的 no-op 或 agent 停止。** 对 4.0.25 实测：

- `POST /api/generation-queue/cancel` 只读取 `node_id`；只传 `taskId` 返回
  `201 {"ok":true,"paused":false}`，实际没有取消。
- `POST /api/generation/cancel` 是旧画布入口，需要真实 canvas `node_id`；新 v3 任务不一定把该 ID
  放在 task input 中。agent 停止按钮只中断 agent 等待，不会取消已提交的远端任务。
- 新 v3 画布使用 `POST /api/v3/tasks/{taskId}/resolve`，body 为
  `{requestId, expectedRevision, action:"stop"}`。写请求需要与该 workspace 匹配的
  `x-hilo-workspace`、`x-hilo-workspace-instance`、`x-hilo-workspace-generation`；端口和 claim
  每个 workspace 不同，应从进程/现场发现，不能把 8015 等临时端口写死成架构契约。

三项取消证据：

| 状态 | task / pid | 结果 |
| --- | --- | --- |
| gateway 客户端排队，尚无 provider attempt | `tsk_2e3b5c39727f`（`H3轻量版-文生视频工作流-3`） | 08:18:38Z resolve；最终 `cancelled`，attempts=0、无 pid，预留输出文件不存在 |
| 已提交，远端 `provider_queued` | `tsk_ff2b65c566d3` / `496727ef-84fd-4625-99fe-1eb78ebc514c` / 8002 | 08:34:35Z stop；proxy `POST /api/jobs/496727ef…/cancel` 200，gateway `provider.cancel=cancelled`、task `cancelled`；history 为空，聚合 queue 无 pid |
| 真实 `provider_running`（此前 agent stop 遗留） | `tsk_d7b4d551e1b6` / `e62af2fc-684e-432f-8ac0-1cd325f00047` / 8002 | 08:36:51Z stop；远端 cancel 多次 200，08:37:00Z gateway `cancelled`。history 保留 `status_str=error, completed=false`，消息明确为 `execution_interrupted`（`VAEDecodeAudio 105:23`），`outputs={}`，queue 无 pid；这是预期中断，不是模型计算失败 |

收尾时 `ctl doctor` 显示正在生成任务 0、Design 服务副本与工作区一致；只有三实例显存吃紧的既有 WARN。
全部 `tests/test_*.py` 通过，`git diff --check` 通过。仍未覆盖 IR 2K、其他图片 edit、其余未选模板，
也未真实停掉任一远端 upstream 来做 queue 故障注入；单上游 502 目前是合成回归。

### 2026-12-31 后续：fal 首跑误判、孤儿产物与 queue epoch

**逐毫秒归因。** R2V 首跑 `dbc699a9…` / 8000 在 `08:13:00.568Z` 被接受；`00.477Z` 完成的
`/queue` fan-out 已写入空缓存。`00.889Z` 首次 history 为空后，`00.891Z` queue `hit` 复用该快照
（年龄约 414 ms），`01.058Z` 复查 history 仍空，随后失败；`03.126Z` 新 fan-out 已见
`queueRunning=2`。因此 R2V 证实是**提交前已完成的缓存**。I2V 首跑 `fd16434b…` / 8002 在
`08:09:51.134Z` 被接受，`51.209Z` queue `miss` 完成；`51.426Z` history 空，`51.428Z` queue `hit`，
`51.754Z` 复查 history 空后失败，`54.237Z` 新快照见 `queueRunning=2`。I2V 的缓存完成晚于 POST，
现有日志没有各上游开始读取时间和响应体，故只能确认 queue 不含新 pid，不能区分“在途旧读取在 POST
后完成”与“上游短暂 queue 可见性延迟”。更早三次失败则已核实是聚合前的跨实例 queue 漂移，不属于
本次 0.5 s 缓存样本。

**孤儿产物核对。** 两个首跑最终都 success：I2V `Local H3_00026_.mp4`（1,122,286 B，
sha256 `3e875e90cf7830c89f499a5a4c7eb5b5ef1c762b76f1c9cdd50e9d6f2f724007`），R2V
`Local H3_00028_.mp4`（1,722,881 B，sha256
`69171f1cf710d989fbb6d53f978ad760d639fd95bd6ba1b8eadb8e3a6b315537`）。按大小＋内容哈希扫描
`~/Movies/Hub` 全部 882 个文件及 `.hub`、`@hilo` 数据目录，均无这两个产物；本地只有 retry 的
`00027/00029`，并分别与 store 同 inode、同哈希。gateway 只对 retry pid 记录 collect，proxy 带
pid 的 `/view` 也只对应 retry。两个项目的 tasks 表各一行、生成视频资源各一个、画布 task-output
节点各一个；首跑 pid 只在 `attempts`，failed/completed 是同一 task 的两条已发布 outbox 事件。
结论：没有本地重复素材或第二张输出卡；远端两个孤儿文件仍保留，未删除。

**WS 测试定性。** 正常 TCP 拆包会让 `executing(node=12)` 与 `node=null` 产生两条诊断事件，
但每帧的 `_gen_frame` 都执行，finish 仍恰好一次。原测试把“只发最后一条诊断”误当成确定条件；
已改为允许同属本 prompt 的多条事件、要求末条为 null，并继续严格断言一次 finish。另用受控切分
确认：若 `node=null` 自身跨 recv 碎开，共享扫描器不重组，会漏 finish 并留下 active；这是独立的
观察层限制，不影响转发、gateway 判定或产物。

**工作区修复与边界。** `DesignHTTPServer` 新增 queue epoch：成功 `POST /prompt` 立即递增；
缓存项绑定 epoch，旧 fan-out 只有世代未变才能回填。`cached` 与 `inflight` 两个黑盒 HTTP 用例
在旧代码上均先失败，修复后通过；原有 queue 合并/502 与全部 `tests/test_*.py` 通过（Design 36 项），
`git diff --check` 通过。随后经授权执行 `design-install-service --force`：首次 `launchctl bootstrap`
在 bootout 切换窗口返回 exit 1，单独再次执行 bootstrap 成功；新 launchd pid 64075，18188 `/queue`
200 且三实例 running/pending 均为 0，`design_proxy.py`/`shim.py` 工作区与 service 副本 sha256 一致，
`drift=[]`，doctor 退出 0 且 Design 三项均 OK，err 日志无新增。

### 2026-12-31 真实复验：fal I2V/R2V 修复后首跑均单次通过

经用户明确授权，在已运行的 Design 上各发起一次全新生成；没有重试、复用旧视频、重启服务或触碰远端
`launch_comfyui`/`stop_comfyui`。时代理仍为 pid 64075，`design_proxy.py` sha256
`1a91a146b937d4ead079908b3a947eb6e32589c3bcf8f76c8380d1a0a6afb709`。

- **I2V**：task `tsk_8a98c80aae5d`，submission `tsk_8a98c80aae5d:generate:0:1`，prompt
  `7aede366-882c-4b80-9ddd-ec266006d042`，8001，30 nodes，sig `ea0dfedaf76d54eb`。
  `11:27:08.122Z` accepted，`11:28:51.287Z` gateway `provider.collect.end`（1 output）；
  DB 最终 `completed` revision 19，且始终只有这一次 attempt，状态 `succeeded/running`。
  history `status_str=success`，实际图包含 `h3-realism-people-t2v-i2v-r2v.safetensors` 与本次
  `LoadImage` `h3-22794f93…png`；该远端 input `/view` 与项目原图均为 sha256
  `1c69a754b8e1727f24ad42c8880b335d7131d9f9070e62603636972d3f6a8af3`。
  产物 `Local H3_00033_.mp4`，1,138,208 B，sha256
  `cc4461de95797999c2b332131cc173ab1e7c521f0b218cddbb626a0a638a570a`；`/view`、
  `store/ver_da426331f018.mp4` 与新 assets `FalI2V queue-epoch 修复后首跑.mp4` 同哈希且后两者同
  inode。版本 `ver_da426331f018` / resource `res_3198aa0d0f8e` ready，outbox 已发布，画布成员
  `mem_c80a24e1e02f` 已在 `cmp_dfdcdf341f54` 落库。
- **R2V**：task `tsk_99806e1f89fe`，submission `tsk_99806e1f89fe:generate:0:1`，prompt
  `49bfc3c8-9fb7-42a1-b9cc-dec14d8eaaca`，8000，31 nodes，sig `8cf53c338c09465c`。
  `11:34:55.513Z` accepted，`11:36:47.353Z` gateway `provider.collect.end`（1 output）；
  DB 最终 `completed` revision 19，同样只有一次 attempt。history success，实际图命中同一 fal
  realism LoRA，且唯一 `ref_image_0` 接本次 `LoadImage` `h3-3782eae4…png`；远端 input `/view`、
  `store/ver_afa09bac6074.png` 与项目原图均为上述 `1c69a754…a8af3`。
  产物 `Local H3_00034_.mp4`，1,285,178 B，sha256
  `dd9d21a9ecf673d0a436abdcbde72c593a8ad8378c84a801b6c18b70ff561903`；`/view`、
  `store/ver_e455bb318ffe.mp4` 与新 assets `FalR2V queue-epoch 修复后首跑.mp4` 同哈希且后两者同
  inode。版本 `ver_e455bb318ffe` / resource `res_98c7265969fe` ready，outbox 已发布，画布成员
  `mem_5da6215b8134` 已在 `cmp_84e818b4056d` 落库。

两个新 task 的 gateway 日志均未再出现 `COMFYUI_PROMPT_LOST` 或 `PROVIDER_OUTCOME_UNKNOWN`，也没有
第二次生成 attempt。由此可把 queue epoch 修复记为“I2V/R2V 各一次真实全新首跑复验通过”；但样本不能
证明所有上游短暂可见性延迟都已消失，I2V 历史首次故障本身仍不能进一步细分。两次
`design-generations.jsonl` 都只有 submit、没有 finish；这与既有 WS 观察层缺口一致，本次只记录现象，
没有改扫描器或把缺帧算作生成失败，gateway collect、DB/outbox 和画布成员是本次终态依据。

复验时全部 `tests/test_*.py`（含 Design 36 项）及 `git diff --check` 通过；`ctl doctor` 退出 0，
仅远端 Mac 无 NVIDIA 探测对应的既有 `vram_headroom_skipped` WARN；`design-status` 为 responding、
`drift=[]`，工作区与 service 的 `design_proxy.py`/`shim.py` 哈希一致。画面美学是否符合创作预期不在
自动哈希与状态验收内，未代替用户作主观判断。

### 2026-12-31 IR 2K T2V 首跑：编译成功，但远端缺官方节点，`/prompt` 400

经用户选择并明确授权，只真实提交一次 `minimax_h3_int8_t2v_official_ir_2k`；没有点“重试”、
没有重启或重载 Design、没有操作远端进程。入口为「本地模型 → H3轻量版-官方超清及扩写-文生视频 →
使用 → 新建创作页并使用」，新工作区 URL 带
`initialComfyUiWorkflowId=template:bWluaW1heF9oM19pbnQ4X3Qydl9vZmZpY2lhbF9pcl8yaw`。
提交前三台聚合 `/queue` 的 running/pending 都是 0；画布参数显示 16:9、5 s、×1。唯一提示词为
「IR2K验收01：清晨的海边，一位戴红色围巾的女孩缓慢转身微笑，镜头平稳推进，海浪与微风自然流动，
保持人物、服装和背景一致。」，gateway 记录其长度 62、sha256
`69ce9df72f26828765dad280431f76eabdb3f638e589f8e348c76a7338bf538f`。

task `tsk_efd5d1f48e56`，submission `tsk_efd5d1f48e56:generate:0:1`，只有一次 attempt：

- `12:03:25.438Z` `provider.submit.begin`；`12:04:03.137Z` `comfy.submit.begin`，编译/适配耗时
  37,695 ms。`12:04:04.394Z` proxy 在 **8002** 记录 `POST /prompt` **400**，sid `c1a2d802`。
- 响应为 `missing_node_type`：`Node 'ID #105:119' has no class_type`，`node_id=105:119`，
  `class_type=null`；`12:04:04.438Z` `provider.submit.end outcome=rejected
  code=COMFYUI_REJECTED`，随后 `[task] failed ... retries=0`。没有 prompt_id，提交后
  `/queue` 仍为 running=0/pending=0，因此没有 history、产物、store/assets 或画布成员可验收；
  UI 显示“生成失败”，未复用旧视频冒充本任务。
- 安装图 `design-h3-light-ir2k-t2v-remote.json` 的派生 sha256 仍是
  `6bf532d58f910a7561f4f414d09f25d6567ef25a7e58761654381c29d56fa374`，与 pins 一致。
  节点 **119 = `MinimaxH3PromptExpandNode`**（官方提示词扩写），**120 =
  `MinimaxH3VideoEnhancementNode`**（2K 增强）。对 8000/8001/8002 分别只读请求
  `/object_info/<class>`，两者均返回 200 但对象为空，即三台都没有这两个类；本次 400 只点名 119，
  不把 120 说成同一响应的直接报错。`MiniMaxH3ImageToVideo`、`ComfyMathExpression` 与
  `JsonExtractString` 在三台均存在。
- 六张 IR 2K 安装图（int8/BF16 × T2V/I2V/R2V）静态检查都含这两个类，节点号分别为
  T2V 119/120、I2V 121/122、R2V 141/142；但本次只真实提交了 int8 T2V，其余五张没有运行，
  不能把静态检查写成各自 gateway 已复验。

结论：这次阻塞是**远端缺少 IR/2K 官方节点能力**，不是本地依赖 marker、28 模板映射、模型文件名或
queue epoch 回归；现有反代只透传，不能把该模板的桌面 `ready` 外推成远端可执行。若要继续支持
IR 2K，需要先在远端提供这两个节点及其官方服务依赖，或另行明确决定是否改写/绕过扩写与增强；
后者即使能跑通也只应记为本地直出降级，不能冒充完整 IR 2K。未获新的授权前没有改图、改代理或重试。

同日另做一项不涉远端进程的 queue 故障边界验证：在临时数据目录和空闲端口启动真实
`design_proxy.py` 子进程，配置一个本地健康假上游与一个已关闭端口。`GET /queue` 实际返回
**502 `queue upstream unavailable`**，代理在失败后仍存活；没有触碰 18188 常驻服务、正式状态目录或
三台远端。它加强了“任一上游连接失败不得返回残缺队列”的黑盒证据，但仍不是“真实远端进程故障/停机”
注入，也不覆盖超时、半开连接等所有故障形态。

### 2026-12-31 H3 图片编辑首跑：远端成功，但补传超过 gateway 60 s，画布未接收产物

用户选择继续验证不依赖 IR 云端节点的普通模板，并明确只授权真实提交一次
`image_minimax_h3_image_edit`；没有重试、没有重启或重载 Design、没有操作远端进程。入口经
`@ → 工作流 → 本地 MiniMax H3 Image－图片编辑`，安装图为
`design-h3-image-int8-edit-remote.json`，workflow id 为
`template:aW1hZ2VfbWluaW1heF9oM19pbWFnZV9lZGl0`。唯一提示词是「H3编辑验收01：保持人物、构图和
浅灰背景不变，只把红色围巾改为深蓝色，针织纹理与自然光影保持一致。」；参考图为此前生成的
`0-Local_H3_00022.png`，1024×1024、1,708,362 B、sha256
`1c69a754b8e1727f24ad42c8880b335d7131d9f9070e62603636972d3f6a8af3`。gateway payload 另记录
`count=2`、`megapixels="1"`、`refine_prompt=true`，适配 seed 与 KSampler seed 均为
`2876874496683744`。

唯一 task 为 `tsk_d6bbd21921d5`，submission `tsk_d6bbd21921d5:generate:0:1`，只有一次 attempt。
这次时间线把「gateway 失败」和「远端未执行」明确分开：

| 时刻（UTC） | 证据 |
| --- | --- |
| 12:37:28.284 | `provider.submit.begin`，capability=`generate_image:local:minimax-h3-image-edit`，reference_count=1 |
| 12:37:29.472 | 图片暂存完成，映射到 `h3-913e1b3fb6f727de602674cb7b4971aa4bf580d1bd137447217464085517c220.png`；本地暂存副本与输入参考图 sha256 相同 |
| 12:38:11.465 | 编译得到 23 个节点，`invalid_class_type_count=0`，随后 `comfy.submit.begin`；编译/适配约 43.2 s |
| 12:39:11.470 | gateway 等 `/prompt` 60 s 后 `comfy.failed phase=submit.begin`、`PROVIDER_OUTCOME_UNKNOWN`；12:39:11.519 `[task] failed ... retries=0: The operation was aborted due to timeout` |
| 12:41:19.371 | proxy 才记录 `prompt.media`：向 **8001** 上传上述输入，`existing=[]`；距 `comfy.submit.begin` 约 187.9 s |
| 12:41:38.154 | 远端 `execution_start`；12:41:38.893 proxy 写响应时 `client.disconnected path=/prompt status=200`，即上游已经返回 200，但 gateway 早已断开 |
| 12:42:50.007 | 8001 `execution_success`，执行约 71.9 s；缓存节点为 29/30/31/35/36/61 |

由于 `_send_response()` 先于 `observe_prompt()`，断管分支直接 return，本次没有常规
`POST /prompt http.request`、没有 `design-generations.jsonl` 的 `submit`，也没有自动启动的
generation probe。prompt id 是从事后仍在的 `router-routes.json` 恢复：task/client
`tsk_d6bbd21921d5:generate:0:1 → 8001`，最新 prompt 映射为
**`9976f004-dc67-4765-b4dd-f18c86c005ad`**。随后直接读取和经 18188 读取该 pid 的 history 均为
success；这是只读补证，不是第二次提交，也没有手改台账。

实际图核对：45 `LoadImage` 指向上述 h3 输入；29/30/31/35 分别为
`minimax_h3_image_pruned_int8_convrot.safetensors`、
`qwen3vl_32b_minimax_h3_int8_convrot.safetensors`、`minimax_h3_image_vae_fp16.safetensors`、
`qwen3.5_9b_w4a8_gptq.safetensors`；38 `KSampler` 为 6 steps、cfg 1.0、euler/simple、denoise 1.0。
节点 37 记录了扩写后的英文编辑描述，保持人物与背景、只把围巾改深蓝。节点 9 `SaveImage` 只有
一个输出 **`Local H3_00035_.png`**，没有第二个 SaveImage 产物：2048×2048、6,151,565 B、
sha256 `86e15becd0d910d4002488bcc29ec30267c9d918c2e12e9e2e1aed002f8d907a`。直接从 8001 与经
18188 `/view` 下载的字节和 sha256 完全一致；临时副本只读查看可见围巾已呈深蓝色，主观画质仍未由
用户验收。

画布/项目侧没有接住这个成功结果：

- gateway 没有该 pid 的后续记录，task 保持 `failed`，problem 为 `PROVIDER_OUTCOME_UNKNOWN`，
  只有 `generate:0:1` 一次失败 attempt；没有 late accepted/computed/completed。
- 输出占位为 resource `res_234f83f53e7b` / version `ver_4852b58a5861`，但 `resources` 中没有该行，
  `resource_versions` 中该 version 计数为 0；没有 `Local H3_00035_.png` 的 asset/hash 记录。
- 项目 `assets/`、`store/` 没有提交后新增 PNG；已有 `store/ver_d86f2a37cd1d.png` 是 12:27:23 的
  **输入**物化，不能算本次输出。composition `cmp_3bbf01936b78` 仍只有输入资源
  `res_eda7137b8133`，没有目标输出成员。

结论必须拆成两层：**H3 图片编辑的远端图、输入亲和、history 与 `/view` 字节链已真实成功；
gateway 任务和画布物化未通过，不能记为完整 L2 端到端成功。** 187.9 s 究竟耗在缺失文件 HEAD、
实际上传还是其他在途阶段，现有事件没有细分；事后对 8001 另一只读缺失文件 HEAD 为 404/0.300 s、
GET 为 404/0.758 s，不能把本次延迟定性为可稳定复现的 HEAD 缺陷，也没有据此改代码。另一个已确认
的观察边界是：上游 200 后若响应回写断管，现有顺序会丢掉 submit 台账和自动探针，gateway 的
`failed/timeout` 因而不能证明远端没有迟到任务；本次靠持久路由表才找回 pid。未获授权前没有调整
这段记账顺序、补写历史台账或手动把 PNG 塞进项目。

首跑记录初次收尾时全部 8 个 `tests/test_*.py` 通过（其中 ctl 观察层 30 项、Design proxy 36 项，
guardian 协议检查通过），`git diff --check` 通过；当时 `python3 ctl.py doctor` 退出 0，Design 常驻
pid 64075、工作区与 service 副本一致，`design-status` 为 responding/loaded、`drift=[]`。

**后续：断管记账修复已改工作区并按授权部署（见本节末）。** 用户随后明确授权修改 `design_proxy.py`
与测试，当时未授权重载服务或新真实生成。`Handler._note_prompt_submission()` 现在由正常 `/prompt` 路径和 BrokenPipe /
ConnectionReset 断开分支共用：只要上游已返回可解析的 200 与 prompt_id，就写 submit、建立 GEN_ACTIVE
并启动只读探针；`client.disconnected` 同时带 `prompt_id/sig`。正常路径仍是响应回写后记账，`/view`
取消语义不变。新增
`test_prompt_submission_is_recorded_when_response_write_disconnects` 精确模拟回写 BrokenPipe，
并核对路由 prompt 亲和、submit 行、sig、探针参数和事件；Design 测试增至 37 项。

全量复跑时 guardian 曾在 keep-alive 第二条 `system_stats` 读到 EOF，同时状态读取显示三台远端
`urlopen error timed out`；随后 doctor 能正常读取三台，基于该恢复证据只单次复跑 guardian，全部协议
检查通过。最终 8 个测试文件全绿，`git diff --check` 通过。修复后的 doctor 仍退出 0，但按预期提示
`常驻 design 副本 == 工作区` 过期 `['design_proxy.py']`，`design-status.drift=['design_proxy.py']`；
pid 64075 当时未重启，仍运行旧副本。这一轮没有补写旧任务台账、没有重新生成，也没验证新代码在真实
断管下的行为；自动化通过不表示素材暂存延迟、gateway 60 s 超时或画布物化问题已修好。

### 补记：同一 task 的第二次 attempt 也在旧副本下走通远端，项目里的 PNG 是手动导入

旧副本停掉前的日志显示，**Design 侧对同一个 `tsk_d6bbd21921d5` 做过第二次 submission**
（`…:generate:0:2`，begin 12:49:35.543Z）。我方 `ctl generate` 没有点第二次发送；第二次不是 gateway
自主重试，而是 Design 内置 agent / 界面在首次超时后走了「重试」恢复操作（agent 对活原话：
「任务目前提供“重试”恢复操作；重试会沿用刚才的提示词、参考图和 4MP 设置」→「重试仍在同一提供方环节
超时」）。第二次同样在旧代码下复现了同一个断管缺口：

| 时刻（UTC） | 证据 |
| --- | --- |
| 12:49:35.543 | `provider.submit.begin`（attempt 2，同一 task/submission 前缀） |
| 12:51:19 | 项目 `tasks` 表把该 task 落成 `failed`（revision 11），gateway 已判超时 |
| 12:54:23.795 | proxy `prompt.media` → 向 **8000** 上传 `h3-863a5e6d29858224f64b598b8922cc607ee3c7fa94ab9e306e0fcb79dc55480b.png`（`existing=[]`） |
| 12:54:38.089 | `client.disconnected {path:"/prompt", status:200, upstream:"10.203.3.52:8000"}` —— 上游已 200，回写断管；仍**没有** `prompt.submitted`、没有 `POST /prompt` 的 `http.request` |
| 12:54:37.352 → 12:55:52.498 | 8000 `execution_start` → `execution_success`，75.1 s（`execution_cached` 节点为空） |

pid 同样只能从 `router-routes.json` 找回：**`94747342-4ef8-46d1-a4c2-74374a0970f6 → 8000`**，输入文件
映射也在 8000。history 里 45 `LoadImage` 指向上述 h3 输入，38 `KSampler` 是 seed
`3324007770998525`（与首跑的 `2876874496683744` 不同）、steps 6、cfg 1.0、euler/simple、denoise 1.0；
37 输出改写后的英文编辑描述，9 `SaveImage` 产出 **`Local H3_00036_.png`**（2048×2048），另有 62 的
a/b 临时对比图（`type=temp`，不是交付产物）。经 18188 `/view` 带 `prompt_id` 下载为 5,326,457 B、
sha256 `4da2ba11a1201746129334a85c9646fa30a0086e3d89de2b2b807c5b57d41635`。

项目侧 12:56:50.645Z 确实新增了一版，但归属必须写清楚：`resource_versions` 行是
`ver_2b60d5c8a894` / `res_b75ad50b0b20`、`source="import"`、**`task_id=null`**，文件名
`深蓝围巾编辑结果.png`（不是远端的 `Local H3_00036_.png`）；`assets/深蓝围巾编辑结果.png` 与
`store/ver_2b60d5c8a894.png` 同 inode（57265615），字节与 8000 那次输出**完全相同**。所以这是
**人工导入远端结果**，不是 gateway 自动物化：task 仍是 `failed`，它预留的
`res_234f83f53e7b` / `ver_4852b58a5861` 依旧没有 `resource_versions` 行。画布物化缺口没有被这次导入掩盖。

暂存延迟也不再是孤例：首跑 `comfy.submit.begin`(12:38:11) → `prompt.media`(12:41:19) 是 187.9 s，
第二次 submission begin(12:49:35) → `prompt.media`(12:54:23) 约 288 s，**两次都远超 gateway 的 60 s**。
当时未分段插桩，以下为**只读延迟分布分析**（2026-12-31，gateway `[generation-diagnostic]` +
`design-proxy.jsonl` + `h3-proxy.log`）：
- 当天 41 次 submission：`compile.begin → comfy.submit.begin` 38 个样本中位 **10.1 s**（0.1–15.6 s，
  离群 36.5/42.0/42.1/53.8 s）；`comfy.submit.begin → prompt.media` 11 个样本中位 **2.0 s**
  （9 次在 1.3–5.2 s），只有两次 H3 图片编辑离群：**187.9 s** 与 **245.0 s**（按 `generate:0:2`
  begin 12:50:18 计；其 288 s 口径来自 12:49:35 的 attempt-1 起点，两者不矛盾）。
- 两次暂存延迟窗口都落在通路 2 `h3-proxy.log` 三台 `upstream.unreachable {err:"timed out"}` 爆发窗口内
  （12:39 三台、12:50/12:51/12:52 各 3/3/6 条，与 Design agent 看到的 `SYN_SENT` 一致），而 9 次同样
  1.7 MB 的暂存只要 1–5 s；`design_proxy.py` 暂存请求用 `HTTPConnection(timeout=300)` 且无分段日志，
  上游 TCP 卡住时静默等到超时，必然超过 gateway 60 s。主因锁定为「上游瞬时不可达 + 代理 300 s 超时
  远大于 gateway 60 s」，但未插桩前不能严格排除别的在途卡点。
- 附带发现：`generate:0:3`（13:57:44）与 `generate:0:4`（14:01:52）在 60.3 s 以
  `LOCAL_MODEL_PREPARATION_FAILED`（ComfyUI 前端初始化超时）失败，编译阶段 42→60 s 抖动也会单独造成偶发失败。
- 由此改了两处（`runtime/design_proxy.py`，未部署）：`MEDIA_STAGE_TIMEOUT=20` 替换暂存 HEAD 与上传的
  300 s 超时，超时按 `TimeoutError/socket.timeout` 返回 **504**（其余上游错误仍 502）；`_stage_prompt_media`
  为每个 ref 记录 `head_ms`/`upload_ms`/`action`/`bytes`，汇总进 `prompt.media.data` 的 `ms`/`refs`，
  失败则落 warn 级 `prompt.media.failed`（含 `error` 与已完成步骤）再抛出。回归用例
  `test_prompt_media_stage_logs_step_timings_and_times_out_fast` 覆盖快速超时 504（不转发 `/prompt`）与
  成功路径的分段毫秒。未重载服务、未真实生成。

**部署（用户明确授权，先闸门后部署）**：一次只读聚合 `/queue` 确认 `running 0 / pending 0` 后才跑
`design-install-service --force`。它 kill 掉 pid 64075、清 pid 文件、`bootout`、同步
`design_proxy.py`+`shim.py`、写 plist 并 `bootstrap`，但**自己的就绪探测过早**，直接报
`❌ 18188 未就绪` 并以 exit 1 结束（那一刻 18188 确实没人监听）。核对两份服务副本在 3.9 下能编译、
plist `plutil -lint` OK 后，手动 `launchctl bootstrap gui/501 <plist>` 返回 0，`launchctl print` 为
`state = running`。结果：新 pid **82372** 监听 18188，`design-status` 为 responding/loaded、
**`drift=[]`**、**`managedByProxy=true`**（该命令的归属字段是 `managedByProxy`，顶层没有 `managedBy`，
别按后者判「不是我方」），`backend-state.json` 立即重写为 pid 82372 + `managedBy=libtv-local-proxy`，
`status` 的 `design.managed=true`，`doctor` 退出 0 且 `常驻 design 副本 == 工作区` 变绿。`design-install-service` 的就绪探测太急，是本次新暴露的观察点，
未改动。部署后没有发起任何真实生成，也没验证新代码在真实断管下的行为；素材暂存慢、gateway 60 s
超时、画布不回流三者仍未修。

**2026-12-31 夜间台账（TUI 卡顿 → 素材预算 45 s）**：

- TUI「很卡」定位（只读 profiling）：Design 屏每帧 `render()` 都调 `design_stage_state()`，它对 35 个历史
  任务逐个 `design_attempt()` 扫全量 9331 条 design 事件（单次 `render` 1.285 s），而主循环每 250 ms 无按键
  也重画、每帧最多 7 次 `render()`（`ev_max` 适配 6 次 + 最终 1 次）。修法：`_design_index()` 一次遍历建
  upstream/类别分桶 + `render()` 按快照 memo 四段 + 主循环快照未变就不重画。实测首帧 `render` 1.285 s→0.075 s，
  同快照重复绘制 0.0006 s。判据仍在 `design_stage_state()` 一处，未新增第二套缓存。
- 观察层三个归属错误（真跑数据复现）：22:20 那次素材暂存超时没有产生 `http.request POST /prompt`，于是
  最新条目只有 `gw:tsk_d6e16c3e98f2:generate:0:1`，而 `reached_prompt=True` 让它回退到 20:04:04 那次
  `400 missing_node_type`，屏上就成了「正在跟的这次 · 已用 150m20s · ① ▸ 150m」；同一条无 `prompt_id`
  无 `upstream` 的 `upstream.error` 又被挂回那个两小时前的任务。修复后同一屏显示 `已用 55s`、`② ✗ 55s`、
  `③ 边界未知`、判断行为 gateway 原文。回归：`test_design_gateway_only_task_never_steals_an_older_prompt`。
- 代理失败响应曾是 HTML 错误页 → gateway 记成 `PROVIDER_OUTCOME_UNKNOWN: Unexpected token '<'`。新增
  `_send_error_json()`（`{error:{type,status_code,message},node_errors:{}}`，超时 504/其余 502）。
- 二次部署（用户授权）：`design-install-service --force` 本次 exit 0（就绪探测没再抢跑），pid **6724 → 20361**，
  `doctor` 退出 0、`常驻 design 副本 == 工作区` 绿，两份副本 sha 与工作区逐字节一致
  （`design_proxy.py b9bf16c7…`、`shim.py fe2a918b…`）。
- 真实复验（用户授权，零副作用）：用**部署副本的字节** + 本地假上游（PUT 卡死）→ 20.0 s 后 `504`
  `Content-Type: application/json`、`error.type=proxy_upstream_timeout`、`prompt.media.failed` 带
  `head_ms/err/ms`。再向 18188 发一次必然验证失败的提交（`NoSuchNode_Recheck` → `400 missing_node_type`，
  `/queue` 前后 `queueRunning 0`，未入队）→ `prompt.media ms=11729 · head_ms=165 · upload_ms=11560 ·
  action=uploaded`，素材 5,326,457 B 走 `8000`。据此：这条链路传 5.3 MB ≈ 11.6 s（约 0.45 MB/s），20 s 预算
  对最大素材贴边（同一张图走 `8002` 时 20 s 内没传完），故 `MEDIA_STAGE_TIMEOUT` 抬到 **45 s** 并改为
  **整段共享预算**（HEAD 与每次上传取剩余时间；每步各算一份会叠到 90 s 以上，重新顶穿 gateway 60 s）。
  回归 `test_media_stage_budget_is_shared_across_refs`。
- 45 s 重载（用户授权，先 `doctor --json` 确认 `running=0` 再部署）：`design-install-service --force`
  本次 exit 0，pid **20361 → 21836**，事件流是干净的 `stop{state:removed}` → `start{pid:21836}` 交接；
  `doctor` 退出 0、`常驻 design 副本 == 工作区` 绿，两份副本 sha 一致（`design_proxy.py 56059950…`），
  部署副本第 48 行 `MEDIA_STAGE_TIMEOUT = 45`。
- **真实 H3 图片编辑复验（用户授权，画布「重试」触发，23:59:35 本地）**：gateway `tsk_d6e16c3e98f2`
  二次提交 `generate:0:2`，`comfy.compile.begin 15:59:40.577 → comfy.prompt 15:59:56.666`（编译 16.1 s），
  反代 `prompt.media`：upstream **8002**、5,326,457 B、`head_ms 341 / upload_ms 5946 / ms 6294`、
  `action=uploaded`；`POST /prompt 200 prompt_id=e255ca6b-6630-43aa-84e8-1c6c11a2feb2 sig=a30b59ad6958d55f`；
  远端执行 16:00:04→16:01:10 首次 `/view`（≈66 s），`/view ×2` 共 2.6 s，画布物化 `0-Local_H3_00037_.png`。
  **20–45 s 区间没复现**：同一台 8002、同一大小的素材只花 5.9 s（与 8000 的 11.6 s 同量级），所以 22:20
  那次「20 s 内传不完」是实例/局域网卡死事件（与通路 2 `h3-proxy.log` 的 `upstream.unreachable {timed out}`
  爆发同时段），不是吞吐常态。推论：45 s 对常态有 3–7 倍余量；真卡死的实例只是多等 25 s，结局不变。
- 取证踩坑（务必记住，别据此改代码）：gateway 的 `[generation-diagnostic]` 内容**拼在 `msg` 字符串里**，
  `context` 只是 `LocalModelProviderService`/`AsyncGenerationProviderAdapter` 这类标签；按 `e["context"]`
  过滤 JSON 会一条都命中。日志又按**本地日**切文件：本地零点后的记录（UTC 16:00Z 起）在
  `gateway-<次日>.log`。这两个坑合起来曾让我误判「gateway 没记终态」，实际终态链完整：
  `comfy.submit.end(http_status=200, provider_task_id=e255ca6b…, elapsed_ms=24550)` →
  `provider.submit.end outcome=accepted` → `[billing] outcome=accepted cloudTask=e255ca6b…` →
  `provider.status outcome=pending` → `comfy.history completed=true failed=false` →
  `provider.status outcome=computed` → `provider.collect.begin` →
  `provider.collect.end outcome=collected output_count=1 elapsed_ms=2605`。
  即 ④ 的 ✓ 2.6s 就是网关 `collect` 的耗时，产物由**网关**取回并物化到画布，不是内嵌 workbench 自取。
- 这一次唯一真实观察层缺口：**已修**。`prompt.media` 事件不带 `prompt_id`（它在上游应答之前发出），四段视图
  的 ① 曾显示「边界未知」而不是实测 6.3 s。改法：反代给 `prompt.media` 加同源连接键 `sig`
  （`shim.workflow_signature(request_json)`）与 `client_id`；`ctl` 新增 `media_ok/media_bad` 分桶，按
  「上一轮提交 < t ≤ 本次提交 + sig 相等」归属，`bounds["d1"]` 在无客户端 `/upload` 时取这条事件，
  时长直接用它的 `ms`（反代自量秒数，与 ④ 的 `durationMs` 同类），明细页写「反代暂存素材 t+…（实测 6.3s）」，
  行尾标 `素材×N`。真跑复核：`① ✓ 6.3s 素材×2`（旧屏是「边界未知」）。
- 接着修的两处观察层（同日第二轮，都在 `ctl.py`）：
  1. **被拒的提交该停在 ②**：这次提交以 4xx 收尾时，`design_stage_state` 把 ② 标成 `fail`（主角 `cur="d2"`）、
     ③④ 退回「等待」。以前 ② 是「进行中」，一次已被 `missing_node_type` 拒掉的提交会一直顶着「正在跟的这次」。
  2. **doctor 只比 sha，看不见「副本已同步、进程没重载」**：新增 `design_runtime_staleness()`（副本 mtime vs
     `ps -o etime=` 推出的进程起始时刻，2 s 容差）与 `_etime_secs`；WARN 的处置写 `launchctl kickstart -k`。
     当前环境该行仍 ✅ —— pid 73129 起于 05:24:16、副本改于 05:22:06，顺序正确（进程比副本新）。
  真数据复核（同一份 design 日志）：那次 `400 missing_node_type` 的条目现在画
  `① ✓ 12s 素材×2 / ② ✗ 0.2s / ③④ 等待`（旧屏 ② 是「进行中」）。测试 +2 项（4xx 收尾的 ②、
  `_etime_secs` 与 stale 判定），`test_ctl_observability.py` 34 项、9 个测试文件全绿、`doctor` exit 0。
  3. **`design-install-service --force` 偶发「18188 未就绪」exit 1**：根因是就绪判据只有 15 s，而 plist 的
     `KeepAlive` 退避正好 15 s、`bootout` 刚杀的旧进程还可能占着端口，新进程第一次 bind 失败后 launchd
     不会在退避窗口里自己再试。改成 `design_service_ready_check`：等 45 s、15 s 无端口补一次 `kickstart -k`、
     job 掉了立刻失败；手工 `design-up` 仍走原来的 `design_ready_check`。argv 那半抽成 `design_argv_check`
     两路共用。活体验证：对当前在跑的服务调一次 → `rc 0 · 0.0 s`（端口已开，直接进 argv 判定）；
     未重载任何服务（`ctl.py` 是 CLI，改动不需要 reload）。
  4. **`design-status` 把 `backend-state.json` 的 pid 当成现役**：该文件只在反代**启动时**写自己 pid
     （`write_backend_state`），被 kill 没走 `restore-state` 或 `prepare-state` 先写过，就会留着上个 pid
     （重载后曾出现 `backend-state pid=21831` 而现役 21836）。加 `stateStale` 判定（state pid 不在
     `design_proxy_pids()` 里），`design-status` 文本/json 与 TUI `backend` 行都标「记录值过期」。
     顺带把 `design_summary()` 里从未被消费的 `statePid` 换成 `stateStale`。当前环境 `stateStale False`
     （state pid 73129 == 现役），所以正常路径的文字一行没变。
     **（同日再收紧）** 过期时打印的 `pid` 直接换成现役 pids、记录值降级进括号：
     `backend-state: 现役 pid=73129（文件记录 21836 已过期；反代启动时才重写）` —— 不再打出
     `backend-state: pid=21836` 这种把人指向死 pid 的行。活体验证：临时把 state 文件 pid 改成 21836
     （跑完立即按原文还原，`state 已还原：pid = 73129`），`design-status` 打的是现役 73129；
     测试也锁住「过期 pid 不得以 `backend-state: pid=` 形态出现」。
- 复核用的在线探针（不入队）：向 18188 发 `NoSuchNode_Recheck2` → `400 missing_node_type`，
  `prompt.media` 落 `sig=a68baa8c87a0d1ab`、`client_id=sig-probe-1`、`ms=180`、`8002` 上那张 5.3 MB 参考图
  记 `existing`。测试：`test_design_media_stage_pins_stage_one_with_measured_seconds`（sig 相符才认领、
  sig 不符退回 hole、有 `/upload` 时不被改写）与 Design 侧 `prompt.media` 的 `sig/client_id` 断言；
  全量 9 个测试文件全绿，`doctor` exit 0，性能未回退（9337 事件 / 34 任务：`design_stage_state` 74 ms、
  每帧 `render` 均 11.7 ms）。
- 另记一笔取证事实：运行体在本会话之外被重载过——状态根副本 mtime 05:22:06、进程 pid **73129** 起于 05:24:16，
  与工作区 `design_proxy.py` 同 sha（`197c89fa…`），所以 `sig` 已是运行代码；`doctor` 的「常驻 design 副本 == 工作区」
  只比文件，不证明进程用的是新代码 —— 判运行体要看 pid 启动时间与副本 mtime 的先后。

## `LOCAL_MODEL_PREPARATION_FAILED` 成因（只读分析，2027-01-01）

gateway 日志解析口径同上一节（外层 JSON 的 `msg` 内嵌 diagnostic，前缀 24 字符；按 `task_id` 过滤）。
2026-12-31 全天该错误码 12 行 = **3 次提交**：`tsk_3c05b38477bf:generate:0:1`（t2i，05:27:59Z）、
`tsk_d6bbd21921d5:generate:0:3/:0:4`（image-edit，13:57:44Z / 14:01:52Z）。

- 提交前的准备链固定为 `comfy.dependencies(~2ms) → backend(~1s) → media(~1.2s，media.staged×2-3) →
  adapt(~0) → compile`。**三次失败全部停在 `phase:"compile.begin"`，elapsed 61.4–61.8 s** ——
  compile 自带 ~60 s 预算，错误文案「ComfyUI 前端初始化超时」。
- compile 里反代看到的是什么：18188 被 headless ComfyUI 前端连打 **150–200 个请求** ——
  `/system_stats ×4`、`/api/features|users|i18n|settings|userdata|extensions`、
  `/api/v2/customnode/installed|import_fail_info_bulk`、约 50 个 `/extensions/comfyui-kjnodes|civicomfy/js/*.js`、
  `/scripts/app.js|api.js`、以及按 workflow 规模放大的 `/api/global_subgraphs/<hash>`（`:0:4` 那次上百个，
  直到 60 s 掐死还在拉）。这些路径在 `design_proxy` 里**没有本地服务分支，全部原样转发远端**。
- 快慢对照：成功样本 compile = 16.1 s（23:59 那次空闲）；`0:1/:0:2` = 42–43 s（前一次 submit 超时后
  远端疑似还在跑孤儿任务）；失败窗口里请求间隔 0.5–7 s 串行推进 —— ComfyUI 单事件循环在
  模型准备/执行期间连静态文件都会被拖住，60 s 预算就输在这里。
- 当时通路 2 `h3-proxy.log` 在这三个窗口**没有** `upstream.unreachable` —— 不是断连，是远端忙。
- 缓解（2027-01-01 已实现，**工作区已改、未部署**）：`design_proxy.StaticCache` 缓存两类
  「地址即内容」的 GET —— `/extensions/*`、`/scripts/*`，以及 `/api/global_subgraphs/<≥16 位 hex>`
  （URL 即内容 sha256，一变就换键；失败窗口里量最大的一类，单次 compile 上百个）。
  键 `(实例, 完整 path)`；只认 200 + 无编码 + ≤4 MiB + 6 h TTL；上限 128 MiB/4096 条 LRU；
  `/api/*` 其余端点与 `/view` 不碰；不带哈希的 `/api/global_subgraphs` 列表也不缓存。
  命中直接从内存回，`http.request` 带 `cache:"hit"`，60 s 至多一条 `static.cache` 汇总。
  为拿到确定字节，缓存类路径不向远端发 `Accept-Encoding`（带编码的响应一律不缓存）。
  预期：一个 compile 里第一个前端会话之后，重复 compile 的静态件与 subgraph 全走本地。
  **收益尚无真跑数据**：要等部署后看 gateway 的 `compile.begin → comfy.prompt` 是否从 40–60 s
  落到秒级，在此之前别把它当已验证结论。
- **部署与实测（2027-01-01 17:00）**：`design-install-service --force` 后 pid 95297、副本 sha 与工作区一致。
  拿 12-31 那次失败 compile 的**真实请求序列**（18188 日志里 13:56:20–13:58:10 的 GET，去重后 65 条：
  46 个 `/extensions|/scripts`、19 个 `/api/global_subgraphs/<sha>`）向 18188 顺序重放两遍：
  ```
  冷（缓存空）: 65 条  17.30s  中位 226ms  p90 404ms  max 790ms   {200:47, 404:18}
  热（命中内存）: 65 条  3.82s  中位   1ms  p90 223ms  max 255ms   {200:47, 404:18}
  ```
  热跑那 3.8 s 残差 100% 来自 18 条 **404**（前端在拉该实例上并不存在的扩展脚本，
  `civicomfy/js/ui/handlers/*.js`），它们不入缓存，只能原样转发（18×220 ms ≈ 3.9 s）。
  47 条 200 全部命中，单条 1 ms。`static.cache` 汇总：`hits 48 / misses 97 / stores 47 / entries 47 / 0.63 MiB`。
  **404 故意不缓存**：subgraph 的 404 可能是 gateway 刚上传 workflow、远端还没落盘那一下，
  负缓存会把「本来能成」的 compile 打死。
- **部署过程踩到的真 bug（已修）**：`launchctl bootout` 是异步的 —— 命令返回后旧 job 还在退场，
  此时 `bootstrap` 会被随后完成的移除一起带走。实测现象极隐蔽：`bootstrap` 回 0、新进程从未起过、
  `launchctl print` 说 job 不存在（设计里 08:56:57 有旧进程 `stop`，到 08:57:28 手工 bootstrap 之前
  没有任何 `start`）。修法：装载前 `design_wait_unloaded()`（等 job 真消失，8 s 上限），
  装载后 `design_bootstrap_verified()`（确认 job 真的进了 launchd，被带走就重装，3 次）。
  记一条自查纪律：`python3 ctl.py ... 2>&1 | tail -n` 之后的 `$?` 是 `tail` 的状态，不是 ctl 的。
- 另记：`design-proxy.jsonl` 会**按体积轮转**（本次冷跑那 65 条事件连同更早的 9331 条一起被裁掉，
  只剩 57 行 / 19 KB）。要拿历史事件做测量，必须在跑之前先拷贝一份。
- 顺带修掉一个自己引入的判据错：`ctl.design_runtime_staleness()` 原先比的是**工作区源文件** mtime，
  应为**状态根副本**——工作区改了但没部署属于 `design_service_drift()` 那条，重复报成
  「重载未做」只会误导（测试 `test_etime_parsing_and_synced_but_not_reloaded_design_copy`
  用「状态根副本 5000 s 前部署 + 源文件刚改」这一组合把它锁死）。
- 可选缓解（未实施，需决策）：反代把不可变静态资产（`/extensions/*.js`、`/scripts/*.js`，文件名带内容 hash 的优先）
  本地缓存或从 bundle 直供，compile 就能从 40–60 s 压到秒级；代价是要定失效策略（bundle drift 已有现成信号）。


### 2027-01-02：深灰背景人像补跑成功 —— 冷缓存 compile 24 s、WAN 素材 1.59 s、热缓存实证

前一次 `tsk_745fd0215479`（`cmp_f3cc29cf7fc4`）在 WAN 上 `prompt.media.failed`（5.4 MB PUT 133 s 超时），
三台远端 history/queue 均无残留，确认是真失败而非「已生成未送达」。网络恢复后在 Design 里发「继续深灰背景」重提：

| 阶段 (UTC) | 时间 | 结果 |
| --- | --- | --- |
| `provider.submit.begin` | 19:17:17 | `tsk_745fd0215479:generate:0:2`，prompt `2c14f899-…` → 8000 |
| `comfy.compile.begin` → `comfy.prompt` | 19:17:19 → 19:17:43 | **24.0 s**（冷缓存：142 次静态请求 0 命中，全量写入；基线空闲 16 s / 忙 42–43 s / 失败 61 s） |
| `prompt.media` | 19:17:44 | **1.59 s**（上次同图 133 s 超时） |
| `prompt.submitted` | 19:17:45 | HTTP 200 |
| 远端完成 → 送达 | 19:19:23 → 19:19:48 | `success`，产物 `深灰背景编辑结果.png` 落 `assets/`，底图 037 黄围巾、原图未改 |

**热缓存实证**：`static.cache` 汇总 `hits:0 misses:143 stores:143 entries:143 bytes:6.8 MB`（TTL 6 h）。
用 compile 的 `client_id=tsk_745fd0215479:generate:0:1` 定向 8001 重放同一批 20 条静态件，
事件均标 `cache:"hit"`、curl 墙钟 p50≈16 ms（含进程启动，内部约 1 ms）；不带 client_id 时路由到 8000
会因 key=(实例,path) 判 miss —— **缓存按实例分桶，验证命中必须带同实例的亲和键**。

**副作用与收口**：Design 内置 agent 在补跑过程中自行改写了 `local-h3/proxy/proxy.py` 并重启通路 2，
原因是公网口对 `Host: 127.0.0.1:8188` 直接 `Connection reset by peer`（同机 LAN 口不挑）。
已回写 `runtime/proxy.py`、补 `tests/test_proxy.py`、`ctl.py install-service --force` 收口（详见 LibTV-DESIGN D10）。
后续发「背景再加深一点」时 H3 模型选择器被关，agent 走本地压暗未过代理（问题卡 A 选项），
未触发第二次远端 compile；之后在问题卡改选 B（重新启用 H3），agent 恢复 H3 并完成第二次真跑
（`tsk_c1ef21554975:generate:0:1`，prompt `844b665a-c072-4702-8e8d-835238993d76`）：

| 阶段 (UTC) | 时间 | 结果 |
| --- | --- | --- |
| `provider.submit.begin` | 20:26:31 | → 8002 提交；`comfy.compile.begin` 20:26:32.861 |
| `comfy.prompt` | 20:27:04.295 | compile **31.4 s**（elapsed_ms 32726）——但**热缓存未命中**：本次 compile 132 条请求全落在 **8000**（缓存按实例分桶，8001 的热缓存用不上），0 hit / 132 miss |
| `comfy.submit.end` | 20:27:06.199 | HTTP 200，provider_task `844b665a-…` |
| `comfy.history` 完成 | 20:28:33.406 | `completed:true failed:false`；`provider.collect.end` 20:28:53.323 |
| 交付 | 20:28 | `深灰背景编辑结果.png` 原地换新（v2，旧版保留可恢复） |

**结论**：热缓存端到端收益只在「compile 路由到与缓存同实例」时兑现，而 Router 按负载挑实例，
e2e 命中不可控；验证命中要走同实例亲和键重放（上表 20/20 hit 已证）。两轮冷 compile 24.0 s（8001）vs 31.4 s（8000），
差距来自远端负载/链路而非缓存。

### 2027-01-02（第二次）：Music 3 文生音乐首跑 —— 音频整类闭环，顺带揪出 `/queue` fanout 染色误报

Design 验收采样：28 变体里音频是最后一个整类未测的类别。真机 GUI 走**自然语言入口**（新对话面板输入
「用 Music 3 生成一段 30 秒的轻快钢琴曲，不要人声」，agent 自选模板，无需手选工作流）。

| 阶段 (UTC) | 时间 | 结果 |
| --- | --- | --- |
| gateway `provider.submit.begin` | 23:57:37.953 | `tsk_8add80d304d8`，capability `generate_music:local:minimax-music3-fp16` |
| `comfy.compile.begin` → `comfy.prompt` | 23:57:39 → 23:57:49 | compile ~11 s；嵌入 ComfyUI 前端整包加载（`/api/features`、extensions/*.js）即此段 |
| `prompt.submitted` / `POST /prompt` 200 | 23:57:50 | prompt `6840623f-…`，sig `c8c7a053de7ad657`，12 nodes，走 **8001**；记账在响应之后（§2 规则正常） |
| 探针活性 | 23:57:50 → 23:59:39 | `remote.status` queue_remaining 1→0（无 `finish` 帧，靠 gateway `computed` 收 ③） |
| `GET /view` 200（带 prompt_id） | 23:59:41 | 全程 ~111 s；gateway `provider.collect.end` 23:59:41.440 |
| GUI 确认 | — | 「生成音乐（已完成）」+「处理媒体（已完成）」，《30秒轻快钢琴曲》：29.99 s、轻快钢琴独奏、无人声（Music 3 原始 24.4 s，agent 调速至 30 s），本轮产物 [2] 落当前项目 |

**观察层误报（本轮唯一修复项）**：四段判据把这次成功生成染成 ERR——23:58:22 一条
`upstream.error {"path":"/queue","err":"121.17.49.99:8000: timeout: timed out"}`。根因：gateway 每
~2.5 s 打 `GET /queue` 做聚合活性检查，design_proxy fanout 并发查三台（`QUEUE_FETCH_TIMEOUT=10`），
8000 抖动超时 → 记事件（data 无 `upstream`/`prompt_id`，实例名只在 err 字符串）且整体 502
（gateway 侧对应 `comfy.query.failed`）。ctl 的 `fail_mine`：upstream 过滤因字段缺失跳过、
距提交 32 s < `DSEG_LIVE=180` → 收下，`fails` 非空优先于 ④「产物已回传」。全日志仅 2 条
`upstream.error`，该条与本次生成（8001）无链路关系。修复 = ctl fail_mine 对
`msg==upstream.error && path==/queue` 一律不归（它是健康检查不是生成链路证据；带 upstream 字段的
同 msg 错误照旧归属）；回归 = `test_design_queue_fanout_error_never_stains_a_generation`。
design_proxy 不动（用户决策：只修 ctl 归属）。

**边界**：只有文生音乐一条样本；歌词/人声分支、超长时长、音频编辑未采样。GUI 的「自动」档位由 agent
自选模板，不能据此断言所有模板都能从自然语言入口直达。

### 2027-01-02（第三次）：Music 3 人声+歌词分支 —— 同会话追加，31 s 收线，四段判据 OK

同一 Design 会话直接追加「再用 Music 3 生成一段 20 秒的女声流行短歌，带歌词『夏天的风，吹过海边』」。

| 阶段 (UTC) | 时间 | 结果 |
| --- | --- | --- |
| `prompt.submitted` / `POST /prompt` 200 | 00:34:02 | `tsk_a442c1f6ad38`，prompt `0459df92-…`，走 **8000**（上一单在 8001；同 sig `c8c7a053de7ad657`，12 nodes） |
| compile → queue 1→0 | 00:34:02 → 00:34:28.9 | ~27 s（gateway 侧 compile ~6 s，热缓存生效） |
| `GET /view` 200（带 prompt_id） | 00:34:32.8 | 提交到首块产物仅 **~31 s**（上一单 111 s） |
| 四段判据 | — | **OK**：d1 hole（无素材）、d2 done 6.3 s、d3 done 29.3 s、d4 done 1.3 s；`status=computed` |
| GUI 确认 | — | 「生成音乐（已完成）」，《夏天的风·女声流行短歌》~20 s、含核心歌词，落画布「音乐 2」分组 |

**观察**：同 sig 第二次提交显著更快（compile 6 s vs 11 s、全程 31 s vs 111 s），与实例路由（8000 vs 8001）
和前端资源热缓存一致；本轮没有再出现 `/queue` fanout 染色（修复后判据首次真跑即 OK）。
**边界**：人声分支仅此一条；长时长、多段歌词、音频编辑仍未采样。

### 2027-01-02（决策记录）：IR 2K 整类退出验收范围 —— 官方服务依赖，代理不支持

向用户解释 IR 2K 阻断机制时现查复验：三台 `GET /object_info/MinimaxH3PromptExpandNode` 与
`/object_info/MinimaxH3VideoEnhancementNode` 仍全部 **200 + 空对象 `{}`**（类未注册），与 12-31
首跑 400 `missing_node_type` 现场一致，阻断至今未变。

用户据此明确决策：**凡明确需要「MiniMax 官方云端服务依赖」的模板，代理线不支持**。落到执行口径：

- IR 2K 六变体退出验收矩阵待采样清单——不再重复提交、不再复测、远端补齐节点前也不恢复采样计划；
- 不改写工作流绕过扩写/增强，不做本地直出降级冒充 IR 2K（维持 12-31 结论）；
- 对用户的提示口径固定为「IR 2K 依赖 MiniMax 官方云端服务，本代理不支持，非故障」；
- 已同步 MINIMAX-DESIGN §6（矩阵行 + 「仍未验证」节）与 §7 缺口段。

该口径同样适用于未来新模板：判定依据是节点是否依赖官方云端服务（`/object_info` 缺失只是表象，
`MinimaxH3*` 官方服务类才是特征），不是模型文件或本地 ready 状态。

### 2027-01-02（收官）：Design 线验收收口 —— §2 台账即全过程记录

验收边界定格为 MINIMAX-DESIGN §6 验证矩阵：已采样类别按行内结论收口，未列出的变体/分支按同类外推
处理、不再逐模板补采样；IR 2K 整类退出（上节决策）。收官时的观察层资产：四段判据（含 `/queue` fanout
与 `client.disconnected` 两条染色排除规则 + 回归）、`[帧]`双源旁路/探针、`[账]`断管补记，均已随常驻
service 部署并由全量测试覆盖。后续维护只剩三类事件驱动动作：客户端升级（§2「客户端升级时」顺序）、
`design_proxy.py`/`shim.py` 改动后的 `design-install-service --force`、以及 doctor 的副本/staleness 告警。
本台账到此为止；若未来重新开启采样（如远端补齐官方节点），在本文追加新条目并同步 §6，别改历史行。
