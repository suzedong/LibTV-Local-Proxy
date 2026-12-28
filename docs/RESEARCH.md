# LibTV 本机调研记录

> 调研日期：2026-12-27 · 提交路径于 2026-12-28 二次修正 · 状态：调研已收敛，实现规格见 `DESIGN.md`
> 工作区：`~/Documents/Code/LibTV-Local-Proxy`

**⚠️ 2026-12-28 修正**：提交层已换代——agent 经 comfy-mcp 的 35 个工具把远端当本机（§2、§4.5），
不再需要自研提交脚本。远端集群事实与既定策略见 §3。

---

## 1. LibTV 应用本体

| 项 | 值 |
| --- | --- |
| 安装位置 | `/Applications/LibTV.app`（Electron，约 1.0 GB） |
| 版本 | 1.1.21 |
| Bundle ID | `com.liblib.libtvdesktop`（LibLib 出品） |
| 运行状态 | 调研时正在运行（主进程 `LibTV Desktop`，内部经 node `child_process` 派生子进程） |

## 2. 应用数据目录 `~/Library/Application Support/LibTV Data/`

```
LibTV Data/
├── cache/LibTVCache/accounts/<acctId>/projects/<pid>/   # 每次运行的缓存
│   ├── submitted_workflow.json   # 提交给 ComfyUI 的 workflow（API prompt 格式）
│   ├── run_info.json             # {chain, port, seed, workflow_sha256, missing, leftover_placeholders}
│   ├── artifacts/                # 产物（mp4/jpg/flac…）
│   ├── replicas/                 # 输入/参考素材副本
│   └── comfyui/                  # 按批次/链路分组（batch2、chains/_b3_t2v 等，
│                                 #   每个 chain 目录内同样有 submitted_workflow.json + history.json + run_info.json）
├── projects/<acctId>/<pid>/      # 项目工作区（宿主管理，勿搬动）
│   ├── project.json              # schema "libtv-project/v1"，workspaceId、primaryRoot、attachedDirectories
│   ├── sessions/  environments/  canvas-replicas/  local-resources/
│   ├── composite-video/  device-results/  apply-patch-journal/ …
├── identity/installation.json
├── cache-management/
└── canda/                        # 内嵌 coding-agent 内核（"canda"）
    ├── settings.json             # plugins: comfyui@public, libtv-app-tools@builtin, unified-computer-use@builtin
    ├── agent-context/ agent-skills/ coding-agent/ plugins/ logs/ run/ data/
```

- 账号 ID：`bfee196bfabb9fdb`；项目：`22044319`、`22048914`、`22049940`、`25841254`

### 核心机制（对做 Local Proxy 最关键）

1. LibTV 把每个生成任务编译成 **标准 ComfyUI API workflow JSON**（`submitted_workflow.json`），
   命名如 `chain: "api_audio_stable_audio_3_sfx"`。
2. 提交到 ComfyUI 实例：`POST /prompt` → `GET /history/{prompt_id}` → `GET /view?...` 取产物。

### ✅ 已证实的真实链路（2026-12-27 二次调研，修正早前推断）

**此前"LibTV 在 127.0.0.1:8000 跑本地 ComfyUI"的说法是错的**——12-27 时生成由 agent 现写脚本直连远端
`/prompt`（那套脚本已废弃）。现行链路：

```
LibTV 画布 → canda agent → mcp__public_comfyui_comfy_local__*（35 个工具）
  → 每个工具 = _run_comfy(...) 包一层 comfy CLI（comfy-cli 1.12.0）
  → comfy run --workflow <path> → "local" 目标解析读 background 键
  → http://10.203.3.52:8000-8002（§4.5 配方，无本机 ComfyUI）
```

证据：
- `comfyui/flux_fill/run1/state.json` 明确记录 `"base": "http://10.203.3.52:8000"`
- 缓存里的 `run_batch2.py`、`run_first_test.py` 等是 agent 当年生成的提交脚本（含远程 IP，已失效）
- `canda/agent-context/project/22049940/` 下有对应任务与 thread 记录

### ✅ comfyui@public 插件解剖（12-27 上午判为"未参与链路"，12-28 修正：**它是通路 2 的主力**）

- = **Comfy-Org/comfy-mcp v0.2.0**（Apache-2.0）+ Canda 补丁 + 捆绑 `comfy-cli` 引擎（1.12.0）
- 启动方式：`.mcp.json` → `python3 bin/server.py`（MCP server 名 `comfy-local`），
  HOME 重定向到 `canda/data/plugins/public/comfyui/home`；工具名前缀
  `mcp__public_comfyui_comfy_local__`
- **35 个工具全部是 `_run_comfy(...)` 包一层 comfy CLI**，不是自己实现 HTTP：

| 工具族 | 工具 | 包装的 comfy 子命令 |
| --- | --- | --- |
| 提交/作业 | `run_workflow`(=`comfy run --workflow`，吃 API **或 UI-export**，`wait=True` 时按节点/采样步推 MCP progress)、`job_status`、`watch_job`、`cancel_job`、`fetch_outputs`、`get_execution_error` | `comfy run` / `jobs …` |
| 工作流槽位 | `list_workflow_slots`、`set_workflow_slot`、`vary_workflow`、`validate_workflow` | `comfy workflow slots/preset` |
| 模板库 | `search_templates`（**内置 558 条官方模板**）、`get_template`、`fetch_template`(=`templates fetch --out`) | `comfy templates …` |
| 节点/发现 | `discover`、`list_nodes`、`search_nodes`、`get_node`、`nodes_inputs/outputs/config/details`、`nodes_deps_on`、`nodes_deped_by`、`detect_runtime`、`get_features`、`get_version`、`deps_parse/scan` | 本地安装扫描 |
| 模型 | `search_models`、`download_model`、`install_models`、`check_models` | `comfy models …` → **硬编码 `127.0.0.1:8188`，必须靠 `proxy.py` 转发** |
| 实例/工作区 | `server_info`、`which`、`get_queue`、`get_logs`、`launch_comfyui`、`stop_comfyui`、`restart_comfyui`、`select_workspace`(Canda 补丁) | `comfy --where local …` |

- **实测调用统计**（两个在用项目的 `session.jsonl`）：
  `search_models`×6、`watch_job`×3、`server_info`×3、`run_workflow`×3、`fetch_outputs`×3、
  `validate_workflow`×1、`search_templates`×1、`list_workflow_slots`×1、`get_template`×1、
  `fetch_template`×1、`get_queue`×1、`get_logs`×1
- **实测提交台账**（`…/public/comfyui/home/Library/Application Support/comfy-cli/jobs/*.json`，3 条全 `completed`，
  12-27 14:38–14:43）：`workflow: projects/25841254/comfy_chenmo_workwear.json`、
  `where:"local"`、`host:"10.203.3.52"`、`port:8000`、产物 `/view?filename=minimax_h3_image_t2i_0021{6,7,8}_.png`
  → 证明 `run_workflow` 经 §4.5 的 background 键直接落到远端，**本机不需要任何 ComfyUI**
- 12-27 上午那两条结论已过期：`config.ini` 当时只有 `enable_tracking=False`、从未 set-default
  → 现已被 §4.5 配方改写（background 键 + 工作区）；「server.py 不读地址环境变量」仍然成立，
  但**不需要**读——地址由 comfy-cli 的配置决定，所以无需 patch 插件
- ⚠️ `launch_comfyui`/`stop_comfyui` 会在 Mac 上试图操作本机 ComfyUI（已实测 `stop` 打到 pid=1 无害）
  → agent 侧应禁用，或靠 `server_info` 先确认没有本机工作区
3. `run_info.json` 带 `workflow_sha256`、`missing`、`leftover_placeholders` —— 说明 LibTV 侧有
   模板→占位符填充→校验 的流水线。
4. 例（22049940 最近一次）：`stable_audio_3_medium` + `t5gemma_b_b_ul2` → KSampler(uni_pc_bh2, 30 steps, cfg 7)
   → `SaveAudioAdvanced(libtv/audio-*, flac)`。

## 3. 远程集群与既定策略

### 远程集群

- 宿主机 `10.203.3.52`（局域网），3 个 ComfyUI 0.49.3 实例：`8000 / 8001 / 8002`，各独占一张 RTX 4090 24GB
- 模型池三端共享：`C:\Users\Lenovo\ComfyUI-Shared\models\`（Windows 宿主）
- 能力偏向：MiniMax H3 图/视频 + Qwen-Image 编辑 + Music3 / Stable Audio 3 音频
- 空闲判断：`/queue` running+pending==0；选路读 `/system_stats` 平铺字段 `vram_free`
- 上传限制：`/upload/image` 不接受 `overwrite=true`；大素材先压到长边 ≤1024

### 既定策略（与 Local Proxy 直接相关）

- **不使用本机 ComfyUI**，一律走远程三实例
- **LibTV 侧直连 `/prompt`，不走 8787** —— 8787 是 MiniMax Design 那条产品线的入口，与本项目并行而非上下级，详见 §6.2
- 只顶替 LibTV 的【生成】类入口（image / video / audio music·sfx），本地推理不耗积分
- 素材理解、剪辑合成、画布编排、导演台等仍必须走 LibTV 原生工具
- 长期规则：发现远程 ComfyUI 可顶替某 LibTV 能力时必须主动提醒（判据：有节点≠能跑，须确认权重实装）

## 4. 待讨论问题（Local Proxy 方向）

1. ~~拦截点在哪~~ → 已查明：**没有固定的 ComfyUI 客户端入口**，生成走"agent 写脚本直连远程"。
   因此 Local Proxy 的候选形态：
   - **A. 本机假 ComfyUI（推荐）**：代理监听 `127.0.0.1:8000`，实现 /prompt /history /view /upload/image /queue /system_stats，
     背后路由到远程三端口。agent/脚本把 base 改成 localhost 即可，其余零改动；
     顺带解决 `10.203.3.52` 硬编码问题。
   - **C. 顶替 comfyui@public 插件**：原判「需 patch server.py，成本高，暂不选」**已作废**——
     插件只是 comfy-cli 的包装，地址由 comfy-cli 的 `background` 键决定（§4.5），**插件零改动**即可远程化。
     唯一需要本机服务的仍是 `models` 族（硬编码 8188）→ `proxy.py` 因此是**必经件**而非兜底
     （实测 `search_models` 是最高频 comfy 工具，6 次）。
2. 提交前的 `workflow_sha256`/`leftover_placeholders` 类校验原先在自研脚本本地侧执行，代理改包不会被 LibTV 拒。
   → 这套校验现由 comfy-cli 的 `comfy workflow slots` / `validate_workflow` 承担，结论不变。
3. 画布上资产的云端身份 vs 本地缓存：✅ 已解决——通路 1 由 shim 回写 `resources/`，
   通路 2 由 `fetch_outputs` 落项目 `comfy_out/`，进时间线再走 `place_local_asset`。
4. LibTV 云 API（积分类：tts、人声分离、云端擦除等）是否也要纳入代理范围——另一条线，未查。

## 4.5 ✅ 已验证：让 comfy-cli 把 10.203.3.52 当本机（2026-12-27 实测打通）

**这条即「通路 2」的实现基础**：comfy-mcp 的 `run_workflow`/`jobs` 族全部经此键落到远端
（实测台账见 §2：3 条 job 记录 `host:"10.203.3.52", port:8000`，全 `completed`）。

comfy-cli（引擎 1.12.0）解析 "local" 目标有**两条不同路径**：

| 命令族 | 解析路径 | 远程化手段 |
| --- | --- | --- |
| `jobs` / `run` / `logs` / `stop` 等 | `host_port.resolve_host_port`：`--host/--port` flag > **config.ini `background` 键** > 127.0.0.1:8188 | 写 background 键即可 |
| `models`（list-folders/list-folder/search/show） | `target.resolve_target(where=...)`：**不读 background**，硬编码回落 `127.0.0.1:8188` | 必须让 8188 有服务 |

### 配方（两步，均已实测）

1. **background 键**（jobs 族直连远程）：
   在 `canda/data/plugins/public/comfyui/home/Library/Application Support/comfy-cli/config.ini`
   追加 `background = (10.203.3.52, 8000, 1)`。
   - 格式 `(host, port, pid)`，config_manager 加载时 `psutil.Process(pid)` 判存活，
     **pid=1（launchd）恒真** → 键不会被清除；服务器存活本身由 HTTP `GET /history`==200 判定
   - 实测：`comfy --json --where local jobs ls`（无 flag）→ `"host":"10.203.3.52","port":8000`，返回真实远程任务
2. **本机 8188 TCP 转发器**（models 族 + 兜底）：
   本工作区 `proxy.py`，`--multi` 映射 8188/8189/8190 → 远程 8000/8001/8002。纯 TCP，HTTP+WebSocket 通吃。
   - 实测：`comfy models list-folders` → 远程 43 个文件夹；`models list-folder loras` → 真实文件列表
   - 等价 SSH 隧道（无需额外代码）：`ssh -N -L 8188:127.0.0.1:8000 <user>@10.203.3.52`（远程已绑 0.0.0.0，直连亦可）

### 引擎手动调用（脱离 LibTV 调试用）

```
CANDA_PRODUCT_PYTHON=/Applications/LibTV.app/Contents/Resources/app-runtime/python/bin/python3.13
PYTHONPATH=<解包后的 vendor-py313.zip 目录>   # bin/server.py 会解包到临时目录；zip 直接进 PYTHONPATH 会因 psutil .so 失败
HOME=<plugin home>
"<plugin>/engine/comfy" --json --where local <子命令>
```
launcher（Go, canda-comfy-engine-launcher）只读 `CANDA_PRODUCT_PYTHON`，exec `python -m comfy_cli`；
vendor 解包 + PYTHONPATH + COMFY_BIN 全由 `bin/server.py` L80-94 负责。

### 注意事项

- `comfy model download` 是**本地文件系统**操作（写入 default workspace 的 models/），不经过服务器
  → 给远程池加模型 = scp 到 `C:\Users\Lenovo\ComfyUI-Shared\models\<folder>\`（共享池，免重启）
- `launch_comfyui`/`stop_comfyui` MCP 工具会操作 Mac 本机（stop 打到 pid=1 无害，launch 应避免）

### ✅ UI「添加模型/本机模型」已验证：不走 comfy-mcp（2026-12-27 解包 app.asar 证实）

- 前端（Next.js `Resources/web/app`）i18n：`localModelSectionTitle`=「本地 H3 模型」、
  「使用个人显卡跑本地 H3 模型，免积分生成」、`localModelHostUnsupportedDesc`=
  「本机 H3 需要 NVIDIA 独立显存，当前系统不在支持范围内」→ **Mac 上此功能不可用**
- 实现在主进程 `app.asar/main/local-h3-startup-dependencies-*.js`：
  1. 自有下载器：硬编码权重 `minimax_h3_{audio_vae_fp32,fl2va_pruned_int8_convrot,ref2va_pruned_int8_convrot,video_vae_fp16}.safetensors`、
     `qwen3vl_32b_minimax_h3_nvfp4_awq.safetensors`、`{0,1}_comfyui_bf16.safetensors`；
     sha256 校验（`/^[a-f0-9]{64}$/`）+ `runtime.json` 清单
  2. 自启私有 ComfyUI：`python_embeded/python.exe -s ComfyUI/main.py --listen 127.0.0.1 --port 0
     --models-directory <私有> --input/--temp/--output/--user-directory --extra-model-paths-config <y>
     [--vram-headroom N] [--fast-disk] --disable-auto-launch`（`python_embeded` = Windows 便携布局）
  3. 直接 HTTP/WS 提交：`/prompt` `/upload/image` `/history` `/ws`——与 comfy-cli/comfy-mcp 零关系
- agent 侧本地生成走 **LibTV 自有画布 MCP 工具**（`mcp-tools-*.js`：`create_video_node`/`generate_video`
  带 quality=轻量版(INT8+NVFP4)/满血版(BF16)），工具描述明确「档位未安装→让用户去『本地模型』页处理」
- **推论**：background/8188 配方只影响 comfy-mcp（agent 的 35 个工具），不影响 UI 添加模型；
  UI 的本机 H3 是 LibTV 私有 ComfyUI（随机端口+私有模型目录），也不读 comfy-cli 配置

### 画布选模型的三条路径（i18n 证据，2026-12-27）

1. **云端模型**：零安装，画布/agent(`create_video_node`) 默认可选，耗积分
   （「你可以改用云端 H3 生成」「它建出的是云端模型节点」）
2. **本机 H3**：须先在「本机模型」页装档位（轻量/满血 + Turbo 加速档），且须**本地会话**
   （`localH3ModelCloudSessionUnavailable`：云端会话不支持本地 H3）；免积分但成片上传云端审核；
   **Windows 桌面端专属**——`modelsDirHostUnsupportedHint`：「本机 H3 只在 Windows 桌面端提供，
   **启动 ComfyUI 也没用**」→ UI 检查平台+GPU，假 ComfyUI 骗不过本机模型开关
3. **远程集群模型池**：不进画布选择器；只能经 agent 的 comfy-mcp 工具（通路 2）或直连 `/prompt` 使用

### 本机 H3 门槛与 Guardian 协议逆向（2026-12-27，回答「叫它以为本机有模型，生成走局域网」）

**门槛链（全部在 main process，已定位到函数）**：

| # | 门槛 | 位置 | 实现 |
|---|------|------|------|
| G1 | 平台 | `model-license-consent-store-CMsG-xoa.js` `function ea(e){return e==="win32"}`（导出 `isLocalH3SupportedHost`） | 一行，darwin 直接 false |
| G2 | 存储根 | `local-h3-startup-dependencies` `Na()`：非 win32 返回 `{kind:"unsupported-platform"}`；`Hc()` 用 `Y.win32.join(LOCALAPPDATA,...)` | Mac 无 LOCALAPPDATA |
| G3 | GPU | `li()`：`e.gpu()` 返回 `non-nvidia/unknown` → throw `accelerator-unavailable`；`Wr()` nvidia 驱动 major≥pn | Mac 必挂 |
| G4 | 安装态 | `Me()` 校验模型文件：size + **headSha256/tailSha256**（首尾块哈希，清单硬编码在 `zr`，如 `minimax_h3_fl2va_bf16` 66GB）；`Fe()` 校验 runtime 目录（`ComfyUI/main.py`+`python_embeded/python.exe`）；`state/runtime.json` manifest（schemaVersion:2, releaseId=`h3-managed-v1-20260928`, forkId=`comfy-v0.36.0-libtv-h3-v1`, upstream=0.36.0, torch=`2.13.0+cu130`） | 权重哈希不可伪造 |
| G5 | 启动鉴权 | **Guardian 协议**（防假 ComfyUI，就是「启动 ComfyUI 也没用」的实现） | 见下 |

**Guardian 协议（已完整还原，可在 JS 侧实现）**：
- spawn：`python_embeded/python.exe -s ComfyUI/main.py --listen 127.0.0.1 --port 0 --models-directory ... --extra-model-paths-config ...`，stdio 管道，父进程监视子进程存活（witness）
- 父→子 bootstrap（56B）：`"H3B1"` + u32BE generation + 16B instance + 32B secret（`ee.randomBytes` 现场生成）
- 子→父 attestation：`[u32BE len][JSON][32B HMAC]`，HMAC=sha256(secret, `"libtv:h3:report-v1\0"+payload`)；JSON 键须排序：`fork_id,generation,instance,model_paths_sha256,nodes,port,upstream_version,version`；父校验 forkId/upstream/gen/instance/port/nodes⊇requiredNodes/model_paths_sha256
- 连接握手：GET `/.libtv/h3/challenge` + `X-LibTV-H3-Challenge-Nonce`(16B hex) → 响应 `{version:"1",generation,instance,proof}`，proof=HMAC(secret, `"libtv:h3:conn-v1\0"+u32BE(gen)+instance+nonce`)
- 每个 HTTP/WS 请求带 `X-LibTV-H3-{Version,Generation,Timestamp,Nonce,Mac}`，Mac=HMAC(secret, `"libtv:h3:req-v1\0"+gen+instance+u64ts+nonce+u16(methodLen)+method+u16(pathLen)+path+wsFlag)；**响应不验签**
- 健康探测：连上后 GET `/system_stats`，`qu()` 校验 `system.os=="win32" && embedded_python==true && pytorch_version=="2.13.0+cu130" && devices[0].type=="cuda" && vram_total>0`
- 客户端传输硬编码 `host:"127.0.0.1", port:<attested port>`

**远端集群前提已验证 ✅**：`curl 127.0.0.1:8188/object_info`（proxy→10.203.3.52:8000）1403 节点，
`MiniMaxH3ImageToVideo/MiniMaxH3ReferenceToVideo/ComfyMathExpression/ComfySwitchNode/ResolutionSelector/VAEDecodeAudio` 等 requiredNodes **全部存在**；
远端是标准 ComfyUI 0.49.3（无 Guardian 验签，`/system_stats` 返回 os=win32/embedded_python=false/torch 2.10.0+cu130——proxy 改写两处字段即可过 `qu`）。

**欺骗方案（两条路）**：
- 方案 A（推荐先试，零 asar 改动）：❌ 不存在——G1/G3 在 JS 里硬编码，没有环境变量后门（已扫 `process.env.*`，无 h3/debug 开关）
- 方案 B（asar patch + shim）：
  1. 备份 app.asar；改 5 个函数：`ea` 放行 darwin、`Na`/`Hc` darwin 路径、`li` 去掉 accelerator throw、`Me`/`Fe` 直接返回 ready、`hf` 去掉 model_paths_sha256 比对
  2. 伪造安装树：`~/Library/Application Support/LibTV/local-h3/{runtime/{ComfyUI/main.py,python_embeded/python.exe(=shim)},state/runtime.json(按 manifest schema 伪造),models/...}`
  3. `python_embeded/python.exe` 放一个 shebang Python shim（Mac 可执行任意文件名）：读 stdin 56B bootstrap → 起本地 HTTP/WS 反代到 10.203.3.52:8000（改写 /system_stats、应答 challenge）→ 用 secret 签 attestation 写 stdout → 常驻保活 witness
  4. 风险：破坏代码签名（Electron 一般仍能跑，需实测）、自动更新覆盖（app-update.yml）、renderer 侧可能还有独立校验（`$s`/`Gs` 等 IPC schema）、Guardian spawn 在 darwin 的行为未知
- 工程量：shim ~200 行 Python + 5 处 minified 补丁；半天到一天试验周期

**✅ 原型已验证（2026-12-27）：`shim.py` + `test_guardian.py` 全绿**
- test_guardian.py 复刻 LibTV 父进程侧（hf/Qu/Qn/qu 逻辑），对 shim.py 走完：
  bootstrap(56B stdin) → attestation(stdout [u32][JSON][HMAC] 验签+键排序+nodes⊇requiredNodes，1403 节点取自远端)
  → challenge/proof → 签名 GET /system_stats（改写后过 qu 四道闸）→ 签名 GET /history（39 条真实远端数据）
  → POST /prompt（远端回校验错误，证明 body 转发通）→ WS /ws 隧道 101
- 坑：ComfyUI /prompt body 须 `{"prompt":<graph>}` 包装；WS Sec-WebSocket-Key 须 base64(16B)（aiohttp 严格校验）
- 剩余工作（未做）：app.asar 5 函数补丁 + 伪造安装树 + 真 app 实测（风险：签名/自动更新/renderer 校验）

### ✅✅ 端到端打通（2026-12-27 深夜，真 app 实测 ready）

**11 处 asar 补丁**（`patch_asar.py`，全部 count==1 断言）：
1. `ea` 放行 darwin；2. `li` accelerator throw noop；3. `Na` darwin 存储根；4. `Hc` storage root 路径；
5. `Fe` runtime 校验直接 ready；6. `Me` 模型组校验直接 ready；7. spawn 前 runtime.json/VC-worker 检查旁路；
8. `hf` 去掉 modelPathsSha256 与安装清单的比对；9. preflight 磁盘空间闸；
10. `Yn`（G6 verify-installation）平台闸 `win32||darwin` + `x64||arm64`；11. `verifyAccelerator` GPU kind 强制 true。

**关键协议修正（真 app 才暴露，test 复刻时曾照抄错误理解）**：
- **报告控制通道是子进程 fd 3（stdio[3]），不是 stdout**：transport `{kind:"bytes",stream:"control"}` 时
  spawn stdio 4 个 pipe，父进程读 `f.stdio[3]`；stdout/stderr 只进 managedLogs。shim 必须 `os.write(3,att); os.close(3)`（EOF 触发 finishReport）。
- **attestation 长度前缀覆盖 payload+HMAC**：`hf()` 要求 `e.length===4+r`，即 `r=len(payload)+32`（不是 len(payload)）。
- **challenge 响应必须空 body + 凭证在响应头**：`nf()` 校验 `o.body.length===0`，
  从 rawHeaders 读 `x-libtv-h3-{version,generation,instance,proof}`；且后续签名请求钉在同一 keep-alive socket 上。
- 报告校验还要求 `nodes` 数组按 UTF-8 字节严格升序（`pf()`），payload 键序=uf 排序、紧凑 JSON（与 `ff()` 重序列化逐字节相等）。

**实测结果**：模型管理页开关托管环境 → `startRequested→spawned→ready`（gen=11，pid 5907，spawnToReady 25.7s，
主要耗时在 shim 拉远端 /object_info 1403 节点）；shim 常驻，challenge/system_stats 均由真 app 发起并通过。
部署细节见 `patch_asar.py` + `shim.py` + `test_guardian.py`（测试已同步 fd3、framing、challenge 头、keep-alive 复用四项复刻，全绿）。
**下一步**：画布本地会话生成 → 观察 shim `POST /prompt` 转发与 WS 进度回流。

### 画布选本机 H3 模型：选择器逆向（2026-12-28）

画布 app 打包在 `main/canvas-headless-bundle.cjs`（6.4MB，含全部 i18n 与模型常量，源路径
`external/liblibai/apps/liblibtv/src/constant/minimaxH3Models.ts`）：

- **模型常量**：`LOCAL_RUNTIME_VENDOR="libtv-local"`；`H3_LITE_MODEL_KEY="minimax-h3-lite"`、
  `H3_FULL_MODEL_KEY="minimax-h3-full"`；`H3_PROMPT_MAX_LENGTH=4000`；`H3_TURBO_DEFAULT=true`。
- **选择器条目**（i18n）：`h3ModelName="MiniMax H3"`；两档位 **H3 轻量版**（tag 轻量版，
  "INT8 量化，消费级显卡可跑"）/ **H3 满血版**（tag 满血版，"BF16 原精度，画质上限更高"）；
  节点 `params.model` 写入 modelKey；节点 config settings=[ratio,resolution,duration,promptOptimize]。
- **会话模式硬约束**：`localH3ModelCloudSessionUnavailable`=「云端会话不支持本地 H3 模型，
  请移除输入框中的 H3 模型，或切换到本地会话后再发送」→ agent 对话必须用**本地会话**。
- **agent 工具链**：`planManagedH3AgentRequest`/`planHeadlessManagedH3Draft`：
  `create_video_node`/`generate_video` 的 `quality=lite|full` → modelKey；已有节点非 H3 本地模型 →
  throw `local-h3-node-required`；quality 与节点 modelKey 档位不符 → `edition-mismatch`。
- **H3 专属开关**：「生成加速」(Turbo，默认开，需装 Turbo LoRA 组件才自动加速)；
  但当前 `buildModel().config.settings` 只登记 `ratio/resolution/duration/promptOptimize`，
  **手动节点未显示 Turbo 开关**；`settings.turbo` 可由 Agent `generate_video` 的 `turbo` 参数写入，
  缺省仍为 `H3_TURBO_DEFAULT=true`（下方有 standard/turbo 实链）。
  「H3 专属提示词优化」= MiniMax 云端服务，联网耗积分（画面仍本机/局域网渲染）。
- **未部署门控文案**：`h3NotDeployed="{name}尚未部署"`、`h3CapabilityMissing="{name}尚未部署当前生成模式"`
  （引导去模型管理装组件）。档位/能力安装态来自 `state/runtime.json`（schemaVersion:2）+ 各能力清单，
  我们目前只把 `Fe()/Me()` 打补丁恒 ready、**尚未伪造 runtime.json**——若画布显示「尚未部署」，
  需按 `Kl()` 的 schema 伪造：`{schemaVersion:2,releaseId,archiveSha256(64hex),expandedBytes>0,forkId,upstreamVersion,installedAt,windowsNativeRuntime}`。
- **运行态提示**：`managedEnvironmentRunningHint`=「现在可以在画布上用本地模型生成视频了」——
  托管环境 ready 后画布入口即开放。
- 成品输出目录：`~/Library/Application Support/LibTV/local-h3/outputs`。

### ✅ 手动节点模型选择器打通（2026-12-28，纯 UI 提交实测）

此前只改 ASAR 后，Agent 可以调用本地 H3，但视频节点底部的模型菜单仍只有云端模型。
原因是还有两道**独立于主进程**的渲染层门禁，不在 `canvas-headless-bundle.cjs` 内：

1. **平台判定**：真正的 Web 产品目录是
   `Contents/Resources/web/app`（Next 服务 `public/` + `desktop-entry.json`），不是 ASAR 内 renderer。
   chunk `public/_next/static/chunks/1sf5mlg78pwma.js` 中：

   ```js
   let n_=["win32"],nM=["darwin","win32"];
   // ...
   :n_.includes(t)?{kind:"supported"}
   ```

   改为等长的 `:nM.includes(t)?{kind:"supported"}` 后，本地 H3 模型组才会注入节点选择器。
   文件长度保持 `208815 B`，原平台锚点与新锚点均有 count==1 断言。
2. **Web 资源完整性校验**：只改 chunk 会被主进程入口代理拦截。日志出现
   `desktop-entry-asset-failed reason="content-verification"`，请求 503，画布表现为
   「项目打开失败」或「网络异常」。`desktop-entry.json` 的 `files[]` 记录每个文件的
   `size/sha256`，根 `desktop-entry.sha256` 又记录清单自身摘要；必须同步更新：
   - `files[path=/_next/static/chunks/1sf5mlg78pwma.js].sha256` 为修改后 chunk 的 sha256；
   - 根 `desktop-entry.sha256` 为修改后 `desktop-entry.json` 原始字节的 sha256。

   只清 Chromium HTTP/Code Cache 不能绕过；旧 immutable 缓存还可能继续展示旧 chunk。
   正确顺序是：**首次启动前**在新副本中写 chunk + 清单 + 根摘要；或退出后清缓存并保证服务端清单一致。

主进程 IPC `local-h3:query-host-support` 实测返回 `supported:true`、`entryEnabled:true`；
`installedCapabilities.lite/full` 的 `standard/turbo` 均含 `t2v/i2v/flf2v/r2v`。
`hostMatch` 仍因 macOS/非 NVIDIA/16 GB 标记 `insufficient`、`recommended:false`，
但它只是推荐度信息，不阻止手动选择；不需要再伪造 `runtime.json`。

**纯手动端到端验证**：在画布添加视频节点，底部模型按钮中选择
`MiniMax H3 → H3 轻量版`，填写提示词并点击节点自己的「生成」（右侧 Agent 输入框未提交）。
任务记录：

- `attemptId=pDT8PBzMyxGxJ4Cz`、`ordinal=13`、`nodeId=v-txDFKK7Qzr`；
- `source.kind="user"`（不是 Agent command）；
- `request={edition:"lite",capability:"t2v",turbo:true,width:864,height:480,frameCount:124}`，三类参考均为空；
- shim 日志 `POST /prompt 200`，工作流使用 `MiniMaxH3ImageToVideo` + `SaveVideo`；
- `phase=succeeded`、`terminalReason=published`、`delivery=delivered`，未使用云端模型或积分。

回写文件
`projects/22049940/resources/视频节点 1.mp4`：668,404 B、864×480、24 fps、124 帧、
5.167 s（H.264 + AAC），sha256 与任务 `outputIdentity` 完全一致：

```
bf6f4b99f4c498389df51aefec4dcd5a4d4709cac7c89d832ffca0e480dd8d66
```

该 Web 补丁已纳入 `patch/patch_web.py`，并由 `patch/build.sh --deploy` 调用；
脚本支持重复执行（已打补丁时只核对，不重复写）。

### ✅ 手动 r2v + Turbo/Standard 同节点对照（2026-12-28）

在项目 `22049940` 新建视频节点 `v-6gEjSr1qrj`，通过节点 composer 的「上传 → 本地上传」分两次加入
一张由 `视频_6.mp4` 抽取的 PNG 和该 MP4 本体；节点显示「全能参考」，模型为「H3 轻量版」，
比例 16:9、480P、5s，提示词优化关闭。两项参考的节点 ID 分别为
`i-T8zPc3rj7e`（图片）和 `v-YyEjPc7Ltf`（视频）。

| 轮次 | attempt / 来源 | request | ComfyUI workflow | 交付与校验 |
| --- | --- | --- | --- | --- |
| 手动 Turbo r2v | `UbeW8gkyDEJ9LT6a` / `user`（ordinal 14） | `lite`、`r2v`、`turbo=true`；1 image + 1 video + 0 audio；864×480、124 帧 | prompt `b7e1319e-46de-486b-bb46-07a148f0c387`；`MiniMaxH3ReferenceToVideo` 同时接收 `ref_images.ref_image_0`、`ref_videos.ref_video_0`、`ref_video_audios.ref_video_audio_0`；挂 `minimax_h3_ref2v_turbo_stepsv2_4step` LoRA，4 步 | `resources/视频节点 1_1.mp4`，1,883,524 B；sha256 `4441f13ee3542b547a304184066275d4eb68105cdc9f260f9d82a2bb149391f0`；24fps、124 帧、5.167s，含 AAC；与 `outputIdentity` 一致 |
| Agent 标准 r2v | `67501a4f-456b-4649-b5eb-44609a20738c` / `agent`（ordinal 15） | **同一节点、同一提示词、同一组 referenceNodes**；`lite`、`r2v`、**`turbo=false`**；864×480、124 帧 | prompt `a08def37-cd01-4187-8e39-f05477775b23`；参考节点和接线不变；**无 Turbo LoRA**，步数原语 `143=20`（Turbo 为开关选择 `144=4`） | `resources/视频节点 1_2.mp4`，1,617,830 B；sha256 `24e867d4d1acf45cb01a7d618c11a6f8ebde614833b4eae407d79747266b4cda`；24fps、124 帧、5.167s，含 AAC；与 `outputIdentity` 一致 |

结论：

- 手动 UI 的图片/视频参考上传、`referenceNodes` 收集、r2v 路由、视频原声作为
  `ref_video_audios`、远端生成、历史规范化和资源回写均已走通；`source.kind=user` 排除 Agent 代提交。
- `turbo=false` 的标准分支也已真机走通，且与 Turbo 使用同一 r2v 图；差异是去掉 4-step LoRA、
  采样步数改为 20。该轮之所以经 Agent，是因为当前手动节点 UI 没有 Turbo 开关，并非标准能力不可用。
- 从 `createdAtMs` 到 `delivery=delivered` 的端到端墙钟分别约 217s 和 781s；这两轮只作功能证据，
  不作为性能基准。全程未点击云端模型，未消耗积分。

## 4.7 ✅ 端到端打通实录（2026-12-28，补丁版 LibTV + shim 反代局域网 4090）

**结论：画布 Agent 用「本地 H3 轻量版」出片成功，产物回流到画布节点并给出本地绝对路径，全程不耗积分、不碰云端。**

链路（一次成功 attempt 的实际事件序列，主进程日志 `~/Library/Application Support/LibTV/logs/main.log`，ts 为 UTC）：

```
LibTV 主进程 spawn python_embeded/python.exe（generation 递增）
  → shim 读 stdin 56B bootstrap（H3B1/gen/instance/secret）→ 随机端口起反代
  → fd3 写 attestation（fork_id/nodes/port…+HMAC）→ close(3) 触发 EOF
  → GET /.libtv/h3/challenge（conn proof）+ GET /system_stats（rewrite 过 qu()）
  → POST /prompt → 上游 10.203.3.52:8000（真 4090，出片 ~140–170s）
  → /ws 隧道透传进度：h3.generation-progress "first-progress" → "listener-ended"
  → GET /history/<promptId> 归一化 + 产物回写 → is() 判定 kind:"completed"
  → h3-runtime-memory-released {generation:5, phase:"succeeded"}
  → background-task-changed status:"succeeded" phase:"delivered"
```

产物回流两级落盘（sha256 逐字节一致 `eb10445a…06268b`，3,139,425 B）：

1. shim 经 `/view?type=output` 原子写入受管目录：
   `~/Library/Application Support/LibTV/local-h3/outputs/<outputNamespace>/video_00001_.mp4`
   （0600、nlink=1、命名空间目录内恰好 1 个文件——`ic()` 判据全部满足）
2. 主进程 delivery 阶段复制到项目资源：
   `~/Library/Application Support/LibTV Data/cache/LibTVCache/accounts/bfee196bfabb9fdb/projects/22049940/resources/本地 H3 视频.mp4`

### 关键坑：history 产物项的严格键集校验（本轮唯一卡点）

`local-h3-startup-dependencies-*.js` 里 `is(e,t)` 是历史校验器，校验顺序（任一失败即 `be()` →
抛「H3 生成 Runtime 响应或操作身份无效」→ `h3-observation-failed {failures:N}` 每 ~32s 递增，
任务永远 running，最终超时/runtime-crashed）：

| 校验 | 要求 |
| --- | --- |
| 顶层 | `Object.keys(history)` **恰好** `[promptId]`（空对象＝`{kind:"pending"}`） |
| status | `status_str==="success" && completed===true`；`error+completed:false` 走 interrupted/failed 分支 |
| prompt | `prompt[1]===promptId` 且 `Ar(prompt[2])===graphDigest`（`Sr()` 稳定序列化，int/float 不影响） |
| outputs | 键必须 ⊆ `{"92"}` ∪ {graph 中 `class_type=="LoadVideo"` 的节点}，且必须有 `92` |
| 产物 | `outputs[92].images.length===1`，且 `Te(item,["filename","subfolder","type"])` **键集完全相等** |
| 文件名 | `Zo=/^video_[0-9]{5,}_.mp4$/u`；`subfolder===record.outputNamespace`；`type===\"output\"` |

原生 ComfyUI（0.49.3）的产物项多带 `metadata` 与 `id` → 每次轮询 `be()`。
**修复：shim 在返回 `/history*` 前把产物项裁成恰好三键**（`_normalize_history()`）。
此前怀疑的 int→float（`denoise:1→1.0`）与 graphDigest 均已被排除。

completion 后主进程用 `Ar([\"h3-authenticated-history-v1\", operationId, outputNamespace,
runtimeGeneration, promptId, graphDigest, fileName])` 做完成凭证，因此 filename/subfolder 不可改写。

### shim 侧实现要点（本工作区 `runtime/shim.py`）

- 回写发生在**响应 /history 之前**（先落盘再让主进程读 completed），临时文件建在 `outputs` 之外
  （`local-h3/`）再 `os.replace` 进命名空间目录，避免 readdir 看到多于 1 个文件
- `BACKFILLED` 去重；已存在同名本地文件直接跳过（幂等）
- 上游实例不能靠环境变量（spawn 会清洗环境）→ sidecar `local-h3/shim-upstream.json`
- 取证：`/tmp/h3_probe/{prompt,history}.json`（`H3_DEBUG_DIR`，注意 history 会被每次轮询覆盖）、事件流 `…/LibTV/logs/h3-shim.log`（JSONL）+ `h3-shim.err.log`（traceback）

### 部署 / 复现步骤

```
# 1) 部署 shim（python.exe 是脚本 + shebang，非真二进制）
{ printf '#!/usr/bin/python3\n'; cat runtime/shim.py; } \
  > "$HOME/Library/Application Support/LibTV/local-h3/runtime/h3-managed-v1-20260928/python_embeded/python.exe"
# 2) 让 LibTV 重新 spawn（generation++）；不要在任务 running 时 kill，否则 H3_INTERRUPTED / h3-task-runtime-crashed
pkill -f "python_embeded/python.exe"
```

运行副本默认是 `/private/tmp/LibTV-P.app`，可用 `LIBTV_RUN_BUNDLE` 改到新副本：

```bash
LIBTV_RUN_BUNDLE=/tmp/LibTV-H3.app ./patch/build.sh --deploy --seed-bundle
```

macOS「App 管理」TCC/`com.apple.provenance` 可能让已启动过的 bundle 内文件即使 owner/mode 正常也
`Operation not permitted`（沙箱开关无关，退出 app、删除 xattr 也不一定能原地写）。
因此 `--seed-bundle` 使用 `cp -R -X` 复制并去除扩展属性；若旧副本无法再次部署，换一个新的
`LIBTV_RUN_BUNDLE` 重新 seed，不要继续在受保护副本上反复尝试。仓库里不放 bundle——
原先的 `LibTV-patched/`（1.0 GB 残破副本）已删除，ASAR 产物只有 `build/app.asar.patched`。
启动务必用 `/tmp` 补丁副本，别被原版 `/Applications/LibTV.app`（逐锚点 `PATCHABLE`）接管；
同 bundle id 多实例时，按可执行路径精确结束旧进程，避免 `osascript quit` 没有命中目标实例。

### ✅ 图生视频链路验证（2026-12-28，i2v / r2v 两轮全绿）

`/upload/image` 是长连接隧道里**唯一**可带 body 的写接口（`nf()` 白名单只放
`GET /prompt|/history|/view|/object_info|/system_stats` + `POST /upload/image`），
主进程对它的响应做严格键集校验（`es()`/`Qt()` 系）：

| 校验 | 要求 |
| --- | --- |
| 文件名 | 本地按 `h3-<uuidv4>.<ext>` 生成，`/^h3-[0-9a-f-]{36}\.(png\|jpg\|jpeg\|webp\|mp4\|mov\|webm\|m4a\|mp3\|wav)$/iu` |
| body | `content-type` 必须匹配 `tf` 的 multipart 正则；multipart 原样转发即可（请求体没有 64 KiB 限制，见下方「r2v 混合参考契约」的更正） |
| 顶层键 | **恰好** `name` / `subfolder` / `type`（可选再带 `asset`） |
| 值 | `name===我们发过去的文件名`、`subfolder===""`、`type==="input"` |
| asset 键集 | **恰好** `id` / `name` / `asset_hash` / `size` / `mime_type` / `tags`（缺/多任一 → 校验失败） |

坑（第二个，已修）：原生 ComfyUI 0.49 的 `asset` 多返回 `preview_url` → 提交即失败。
**修复：shim `_normalize_upload()`** 裁顶层键并把残缺 `asset` 整个丢弃（`asset` 是可选字段，宁缺毋滥）。
取证对比可见效果：`/tmp/h3_probe/upload_raw.json`（上游原始，含 `preview_url`）
vs `/tmp/h3_probe/upload.json`（归一化后，6 键 asset）。

两条 capability 的实际图差异（`/tmp/h3_probe/prompt.json` 实测）：

| | i2v（generation 6） | r2v（generation 7） |
| --- | --- | --- |
| 主节点 | `MiniMaxH3ImageToVideo` | `MiniMaxH3ReferenceToVideo` |
| 输入接法 | 同一模板节点，只填 `first_frame=["114",0]`（未填的 `last_frame` 被 host 丢弃） | `ref_images.ref_image_0/1` → `LoadImage` 137 / 139（模板槽 `Ia.r2v.images=["137","139"]`，超出则新建 `libtv-ref-image-N`） |
| UNET | `minimax_h3_fl2va_pruned_int8_convrot.safetensors`（**lite 版 t2v/i2v/flf2v 共用同一个 frame 权重**，不存在 t2v 专用 unet） | `minimax_h3_ref2va_pruned_int8_convrot.safetensors` |
| turbo LoRA | `minimax_h3_fl2v_turbo_8step_v1.0_comfyui_bf16.safetensors`（t2v/i2v/flf2v 共用） | `minimax_h3_ref2v_turbo_4step_v0.1_comfyui_bf16.safetensors` |
| 共用 | `qwen3vl_32b_minimax_h3_nvfp4_awq` clip + `minimax_h3_video_vae_fp16` / `minimax_h3_audio_vae_fp32` | 同 |

权重清单在 `model-license-consent-store-*.js` 里是硬编码 artifact 组：
`h3-lite-frame-model`（fl2va int8_convrot，20,970,379,616 B）/ `h3-lite-reference-model`（ref2va int8_convrot）/
`h3-lite-text-encoder`（nvfp4_awq）/ `h3-common-vaes`；turbo 组 `t2v=i2v=flf2v=fl2v_turbo_8step`、`r2v=ref2v_turbo_4step`。
远端 `10.203.3.52:8000/object_info` 已确认这 4 个文件全部实装（UNETLoader 14 项、LoraLoaderModelOnly 11 项可见）。

数量约束（`model-license-consent-store-*.js`）：`r2v → images>=1`；其余
`videos+audios===0 && images===(t2v?0 : i2v?1 : 2)`（flf2v=2）。
**capability 由画布 Agent 自行判定，1 张图必然被路由到 i2v**；要跑 r2v 必须在指令里
显式写「模式=参考生视频 / capability 传 r2v」并给 ≥2 张参考图，否则不会触发。

实测结果（本机 shim + 局域网 4090，零积分）：

```
i2v: 1 upload → prompt 200 → outputs/13994541-…/video_00001_.mp4 2,754,888 B
     → resources/视频.mp4   sha256 a0647561…fa461（736x1312 / 24fps / 5.17s）
r2v: 2 upload → MiniMaxH3ReferenceToVideo → outputs/f95fa555-…/video_00001_.mp4 3,575,590 B
     → resources/视频_1.mp4 sha256 74e2729f…f66ee（736x1312 / 24fps / 124 帧 / 5.167s）
     终态 h3-runtime-memory-released {generation:7, phase:"succeeded"}
     background-task-changed status:"succeeded" phase:"delivered"，observation-failed 0
```

`SaveVideo` 的 `filename_prefix` 即 `<outputNamespace>/video`，落盘名 `video_00001_.mp4`，
两级落盘 sha256 逐字节一致；delivery 到项目资源后的文件名跟随节点标题（非固定）。

### ✅ flf2v（首尾帧）验证（2026-12-28，generation 8，全绿）

**flf2v 不是独立节点类**：`local-h3-startup-dependencies-*.js` 里只有
`MiniMaxH3ImageToVideo` 与 `MiniMaxH3ReferenceToVideo` 两个类，flf2v 复用
`MiniMaxH3ImageToVideo`，靠模板槽位区分（`Ia.i2v.images=["114"]` vs
`Ia.flf2v.images=["114","127"]`），提交后实测接线是：

```
105:104 MiniMaxH3ImageToVideo  first_frame=["114",0]  last_frame=["127",0]
        width/height/length = 736 / 1312 / 124      unet = minimax_h3_fl2va_pruned_int8_convrot
        clip=["105:13"]  vae=["105:11"]             lora = minimax_h3_fl2v_turbo_8step_v1.0_comfyui_bf16
114 LoadImage  h3-c21d32fe-….png   ← 第一帧（2720x1536）
127 LoadImage  h3-d4e5d0ab-….png   ← 尾帧（1376x768）
92  SaveVideo  filename_prefix "a2ab4516-…/video"
```

要点：**flf2v/i2v/t2v 模板的节点 id 带 `105:` / `140:` 前缀**（模板限定名），只有
`LoadImage`(114/127)、`SaveVideo`(92)、VAE(119/120) 是扁平 id；`outputs` 仍必须挂在键 `92` 下，
`is()` 的校验因此不受影响。

顺带挖到帧数公式（节点 `105:107` = `ComfyMathExpression`）：
`max(5, round(a*24)) + (5 - (max(5, round(a*24)) % 17)) % 17`，`a` 为秒数（`105:111` PrimitiveFloat）
→ 5 秒 ⇒ 120 → **124 帧**（规则是补齐到 `帧数 % 17 == 5`），这解释了实测 `length:124` / 5.167s。

首尾帧语义用 PSNR 定量验证（ffmpeg 中心裁 9:16 → lanczos 到 736x1312 后比对）：

| 比对 | PSNR |
| --- | --- |
| 输出首帧 vs 第一帧输入 | **11.90 dB** |
| 输出末帧 vs 尾帧输入 | **28.73 dB**（几乎逐像素一致） |
| 对照：输出首帧 vs 尾帧输入 | 8.51 dB |
| 对照：输出末帧 vs 第一帧输入 | 8.64 dB |

配对方向差 3–20 dB，说明两图确实按 first/last 顺序生效、没有接反。
不对称（末帧贴得极紧、首帧被重组）是 H3 自身行为：输入是横构图，被重组成 9:16 竖构图时首帧内容会重新取景。

回流与终态：`outputs/a2ab4516-…/video_00001_.mp4` 3,105,565 B
→ `resources/视频_2.mp4`，sha256 `45cf533f…c2eef0` 逐字节一致；
`h3-runtime-memory-released {generation:8, phase:"succeeded"}` →
`background-task-changed status:"succeeded" phase:"delivered"`，`observation-failed` 计数 0。
上游 `/history` 原始响应里产物项仍带 `metadata` + `id`（见 `/tmp/h3_probe/history.json`），
`_normalize_history()` 依旧是必需的。

触发 flf2v 的指令要点：画布 Agent 面对 2 张图会在 r2v / flf2v 之间自行选择，必须显式写
「模式=首尾帧，capability 传 flf2v，第一帧=X、最后一帧=Y（按此顺序）」，否则会被路由成 r2v。

### r2v 混合参考（ref_videos / ref_audios）契约（静态逆向；下列实链结果见后续小节）

更正早前的错误说法：**`/upload/image` 的请求体没有 64 KiB 限制**。两个常量各是各的：

| 常量 | 位置 | 含义 |
| --- | --- | --- |
| `Br = 64*1024` | `model-license-consent-store-*.js` | `LOCAL_H3_PROMPT_OPTIMIZE_BODY_MAX_BYTES`，**prompt 优化请求**（JSON）的 body 上限 |
| `Yt = 64*1024` | `local-h3-startup-dependencies-*.js` | `es(nt(X, Yt), z)` —— 上传**响应**的读取上限（JSON 很小），不是请求上限 |

真正的素材上限是 `LOCAL_H3_INPUT_LIMITS`（`rt`）：

```
image  maxCount 9,  maxBytes 16 MiB     image content-types: png / jpeg / webp
video  maxCount 3,  maxBytes 50 MiB     video:  video/mp4 / quicktime / webm
audio  maxCount 3,  maxBytes 15 MiB     audio:  mpeg / wav / mp4 / aac / flac
maxTotalCount 12 · minClipSec 2 · maxClipSec 15 · maxTotalSecPerKind 15
```

`Kt = {images:9, videos:3, audios:3}` 是构图时的槽位上限（与上面一致）。
上传走同一个 `/upload/image` 端点：`h3-<uuid>.<ext>`，扩展名由 content-type 反推
（`Jo` 正则里带 mp4/mov/webm/m4a/mp3/wav 正是因为如此）；视频先 `Buffer.from(bytes)` 全量读进内存，
并带 `hasAudio` 标记。

r2v 专属的图构建规则（`hn()`）：先把模板里所有 `ref_(images|videos|video_audios|audios).*` 槽删干净再按实际输入重建：

```js
// 图：模板槽 Ia.r2v.images = ["137","139"]；超出槽位则新建 LoadImage
for (i of images) { const u = slots[i] ?? `libtv-ref-image-${i}`;
    i < slots.length ? setExisting(u,"LoadImage","image",name) : addNode(u,{class_type:"LoadImage",inputs:{image:name}});
    gen[`ref_images.ref_image_${i}`] = [u,0]; }
for (const id of slots.slice(images.length)) delete graph[id];      // 没用到的模板节点会被删除
// 视频：每个两级节点
for (i of videos) { u=`libtv-ref-video-${i}`; d=`libtv-ref-video-components-${i}`;
    addNode(u,{class_type:"LoadVideo",inputs:{file:name}});
    addNode(d,{class_type:"GetVideoComponents",inputs:{video:[u,0]}});
    gen[`ref_videos.ref_video_${i}`] = [d,0];
    if (hasAudio) gen[`ref_video_audios.ref_video_audio_${i}`] = [d,1]; }   // 视频自带音轨才接
// 音频
for (i of audios) { u=`libtv-ref-audio-${i}`;
    addNode(u,{class_type:"LoadAudio",inputs:{audio:name}});
    gen[`ref_audios.ref_audio_${i}`] = [u,0]; }
```

这解释了 `is()` 里那句奇怪的产物校验 `ns()`：**outputs 的键必须 ⊆ `{"92"}` ∪ 「class_type 为
LoadVideo 的节点」** —— 因为 `LoadVideo`/`GetVideoComponents` 会在 history 里产生额外输出项。
远端 `10.203.3.52:8000` 三个节点都在：`LoadVideo(file)` / `LoadAudio(audio)` / `GetVideoComponents(video)`；
LibTV 自己出的 mp4 带 AAC 音轨（5.167s，落在 2–15s 片段窗口内），可直接当视频参考喂进去。

### ✅ r2v 混合参考（图片 + 视频）实链（2026-12-28，两轮全绿）

两轮提交的实际图（`/tmp/h3_probe/prompt.json`），`MiniMaxH3ReferenceToVideo`(136)：

```
ref_images.ref_image_0            → 137 LoadImage  h3-….png
ref_images.ref_image_1            → 139 LoadImage  h3-….png
ref_videos.ref_video_0            → libtv-ref-video-components-0 [0]
ref_video_audios.ref_video_audio_0→ libtv-ref-video-components-0 [1]     ← 视频带 AAC 音轨才接这一路
libtv-ref-video-0 LoadVideo {file:"h3-….mp4"} → GetVideoComponents {video:[libtv-ref-video-0,0]}
```

远端 `/history` 直接印证了产物键校验的设计：该 prompt 的 `outputs` 键是
`["libtv-ref-video-0", "92"]` —— 正是 `ns()` 允许 「`{"92"}` ∪ LoadVideo 节点」的原因。
上传的参考视频 3,999,432 B / 5.17s（`maxBytes 50 MiB`、`2–15 s` 窗口内），走的还是同一个
`/upload/image`，扩展名 `.mp4`（`Jo` 正则放行）。

两轮结果（`attempt a4331f30` / `9ee35191`）：

```
1) outputs/fd382182-…/video_00001_.mp4 3,501,070 B → resources/视频_3.mp4  sha256 9f215983…3103f
2) outputs/a981e137-…/video_00001_.mp4 3,520,991 B → resources/视频_4.mp4  sha256 23b5497b…ca4c5c
   均为 736x1312 / 124 帧 / 5.167s，双流 h264 + aac；status succeeded / phase delivered，observation-failed 0
```

host 还会把参考素材写成带标签的提示词片段喂给模型（`LOCAL_H3_PROMPT_REFERENCE`），实测 prompt 里出现
`<Picture 1> 是橘猫望窗图… <Video 1> 是最新那段本地生成的橘猫视频，取其运动节奏…`。

### ✅ r2v 溢出参考图（`libtv-ref-image-N`）实链（2026-12-28）

3 张参考图 > 模板槽位 2，host 按 `hn()` 的溢出分支新建 `LoadImage` 节点（不是复用模板槽位）：

```
ref_images.ref_image_0 → 137                LoadImage h3-7ed58668-….png     (模板槽位)
ref_images.ref_image_1 → 139                LoadImage h3-e40e7eae-….png     (模板槽位)
ref_images.ref_image_2 → libtv-ref-image-2  LoadImage h3-f83ecccc-….png     (溢出新建)
```

远端 `/history`：prompt `2fce7dc8` status success，`outputs` 键只有 `["92"]` —— 溢出节点不带产物项，
`ns()` 依旧通过；图节点总数 22→23。本轮 3 次 `/upload/image`（无视频），
产物 `outputs/136ce9bc-…/video_00001_.mp4` 3,557,851 B → `resources/视频_5.mp4`，
sha256 `00bed974…65ee6b` 两端一致，736x1312 / 124 帧。

> 附带结论：之前「Agent 只肯接 2 张图」不是工具上限，而是画布上确实没有第三张要求的素材；
> 明确要求「用画布现有素材里再挑一张」后一次就溢出成功。手工连线 UI 不必再走。

### ✅ r2v 独立音频参考（`ref_audios` / `LoadAudio`）实链（2026-12-28）

素材：`ffmpeg -i 视频_5.mp4 -vn -c:a copy` 抽出的 AAC 轨，5.167s / 84,545 B / 32 kHz，
容器 `.m4a`（在 `audio 3×15 MiB`、`2–15s` 窗口内）。通过 Agent 输入框「添加附件 → 本地上传」导入，
附件 chip 随消息一起提交；不要用 `cmd+a` + `Delete` 清 composer（画布聚焦时可能误删节点）。

实际图（`prompt_id 28a51150`，远端 `/history` status success，`outputs=["92"]`）：

```
ref_images.ref_image_0 → 137                LoadImage h3-73f9117b-….png
ref_audios.ref_audio_0 → libtv-ref-audio-0  LoadAudio {audio:"h3-9e74eb53-….m4a"}
```

与静态逆向一致：音频不复用模板槽位，固定新建 `libtv-ref-audio-${i}`；本轮 2 次 `/upload/image`
（1 图 + 1 m4a），prompt 中以 `<Audio 1>` 引用。产物
`outputs/b3e87593-…/video_00001_.mp4` 3,324,928 B → `resources/视频_6.mp4`，
sha256 `8093522d…b04d730` 两端一致，5.167s，h264 + aac，`observation-failed` 0。

至此 r2v 的三类参考（`ref_images` 含溢出、`ref_videos`/`ref_video_audios`、`ref_audios`）均已实链覆盖。

### 失败码观测表（便于后续回归定位）

| 现象 | 根因 |
| --- | --- |
| `h3-observation-failed {failures:N}` 递增 | history 产物项键集不合法（metadata/id） |
| `h3-task-runtime-crashed reason:"runtime-crashed"` | 任务中被 pkill（部署时机错） |
| `H3_INTERRUPTED` | 上游/本机被打断 |
| `H3_TARGET_NOT_LOCAL_NODE` | 重试指向了非本地 H3 节点 |
| 上传后提交即失败（无 running 任务） | `/upload/image` 响应顶层键或 `asset` 键集不合法（原生多带 `asset.preview_url`） |

## 5. 下一步可做的验证实验

- 让 shim 支持**并行多 attempt**（多命名空间同时回写）与队列选路（8000/8001/8002 按 `vram_free`）
- 伪造 `state/runtime.json`（schema 见本文「画布选本机 H3 模型：选择器逆向」末段），看能否把模型管理页从「补丁恒 ready」升级为自洽状态
- ~~图生视频链路（`MiniMaxH3ReferenceToVideo` + `/upload/image`）跑通与否尚未验证~~
  → **已验证，i2v / r2v 双轮全绿**，见 §4.7「图生视频链路验证」
- ~~补齐 `flf2v`（首尾帧，2 张输入图）~~ → **已验证全绿**，见 §4.7「flf2v（首尾帧）验证」
- ~~带 `ref_videos` / `ref_audios` 的 r2v 混合参考形态~~ → **全部实链验证**：
  `ref_videos` + 视频自带音轨（`ref_video_audios`）、`libtv-ref-image-N` 溢出（3 图）、
  独立 `ref_audios`（`LoadAudio`，m4a/AAC）均通过，见 §4.7
- 把 shim 的产物回写改成流式（大文件时 `/view` 全量 read 会占内存）

## 6. MiniMax Design 兼容调研（2026-12-28）

> 起因：`本项目要兼容 MiniMax Design`。本节只记录**事实与边界**，不写实现规格；
> 结论先行，其次取证，最后给可选路径与需拍板项。
>
> **定位约束（2026-12-28 用户明确）**：本项目**不做协议转换代理**，不接管 Design 的云 API /
> Vibe DAG / 计费估价，也不把它翻译成 ComfyUI 协议；目标只有一个——
> **把局域网 ComfyUI 伪装成 Design 眼里的「本机托管 ComfyUI」**，让 Design 既有的 ComfyUI
> 客户端（iframe 编辑器与 `comfyui_local` 画布能力）原样使用远端 4090。
> 因此 §6.2 的面 A **明确不在本项目范围内**，只作为边界记录。

### 6.0 一句话结论

**MiniMax Design 不需要在本项目重新逆向。** 它有**两个互不相干的面**：

| 面 | 劫持点 | 与本项目定位的关系 |
| --- | --- | --- |
| **面 A** 云端网关 | 云 API 基址 `https://design.minimax.cn`；改 `gateway/dist/main.js` 可改指本机 8787，再做云协议↔ComfyUI 的转换 | ❌ **不做**（违反「不做协议转换」）；且已被独立项目覆盖：`~/Documents/Code/MiniMax-Design-Local-Proxy` |
| **面 B** 托管 ComfyUI 后端 | `bundled-plugins/comfyui` 的 `hub/start-backend.py` 拉起本地 ComfyUI，固定 `127.0.0.1:18188` | ✅ **唯一目标**：纯 HTTP/WS 透传 + 少量本地状态伪装，与 LibTV shim 同构，且**没有 Guardian 那种防伪协议** |

⇒ 面 B 的工程难度低于 LibTV 通路 1（无签名、无 attestation、无 asar 门禁）。
需要过的不是协议关，而是**让 gateway 相信「后端已安装、且就是它托管的那一个」**这三道本地状态检查（§6.3）。

### 6.1 取证基线（4.0.24，2026-12-28）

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

### 6.2 面 A：云端网关劫持（明确不做，仅记录边界）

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

### 6.3 面 B：托管 ComfyUI 后端（空白面，本项目可低成本接管）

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

### 6.4 与 LibTV 的同构对照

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
| 多实例选路 | 🔶 §11.1 未实现 | ✅ 已有（轮询 + 同实例上传/执行/下载 + 实例切换指标） |

> 反向可借鉴项：Design 侧已经跑通的「同实例亲和（上传→执行→下载）」正是本项目 §11.1 的最大短板，
> 且它的实现比本项目设想的「`/queue` + `vram_free` 选路」更简单——按任务轮询分配即可满足单机单人场景。

### 6.5 唯一路径：把 18188 变成「Design 托管的本地 ComfyUI」

不做面 A 的协议转换，也不合并两个项目。分两层验收，**L1 是 L2 的前置**：

| 层 | 范围 | 需要的东西 | 状态 |
| --- | --- | --- | --- |
| **L1 后端可达** | 插件 iframe 编辑器打开、排队、看进度、经 `/view` 预览结果 | 18188 HTTP/WS 反代、`system.argv` 改写、`current.json` + `.ready` + `backend-state.json`、插件脚本 venv | 🟢 direct run 已完成排队、远端执行、`/view` 与 v3 画布回流；画布卡片 `/run` 的 ack 断链仍在，普通 UI 箭头未验收 |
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
  **结论：当前 `/run` 的断点是“focus 消息没有被翻译成 v3 插件编辑器打开/工作流加载请求”，
  不是 `/prompt` 关联错误；补 `session_id` 只能改变投递目标，不能单独修复断链。**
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
  URL**。这次没有验证 I2V/R2V，也没有修复画布卡片箭头的 `pluginOpenRequest` 断链。
- 若 18188 未监听，Design 会从「无法访问」转到约 0.83 GB 的后端下载/更新提示；这不是下载授权，
  不要点「立即更新」，先恢复代理并确认 `design-status` 的 argv/base-directory 与状态文件。

### 6.6 决策现状

| # | 问题 | 现状 | 建议 |
| --- | --- | --- | --- |
| 1 | 验收边界是 L1 还是必须到 L2 | L1/L2 已完成 28 个官方 installs、派生图冻结与 26 个唯一依赖预检；真实 fal LoRA 已同时部署到远端共享目录和 Mac 桌面检查根，最终 28 项全部 installed/selectable/ready、桌面依赖缺失为 0。补入两个 Qwen int8 权重后仍有 6 个 BF16 变体缺远端权重，不能凭 ready 认定可生成。一次 T2V internal direct run 已验证 `/prompt`、远端 success、`/view`、MP4 物化与 v3 视频节点回流。画布卡片两次 `/run` 未到 `/prompt`，断点是 `pluginOpenRequest` 在 `resource_v3` 无人消费；未定向广播是次要问题，补 `session_id` 不足以修复 | 自动化可走 `runForRuntimeSession` 直达编译/排队，但仍是真实生成入口，必须逐次获授权；若修 UI 链，在 v3 适配层接通 `pluginOpenRequest → enter`。I2V/R2V/LoRA 与新增图片/音频尚未做生成验证，不要把 readiness 当生成成功 |
| 2 | 反代代码放哪 | **已定并落地** `runtime/design_proxy.py`，独立于 8188 TCP 转发与 LibTV shim；复用 shim 的 JSONL 事件格式 | 不引入 FastAPI/任务台账，不复用 8787 云协议转换 |
| 3 | 插件 `ensureEnv("comfyui")` 是否允许自动建空 venv | 该插件无 `requirements.txt`，通常只建 venv；未实测 | 允许 Design 自建；若它联网装依赖失败，再单独预置，不修改 gateway |
| 4 | 18188 常驻方式与端口冲突 | `ctl design-up` 已实现；端口被非本方后端占用时拒绝启动，`design-status` 可只读核查 | 长期常驻仍需人在终端执行；未新增 LaunchAgent |
| 5 | 多实例策略 | 首版已采用轮询 + `prompt_id/client_id/filename` 内存亲和，不做 VRAM 选路 | 单 client 边界可用；多 client 队列聚合留到真出现需求时 |

---

## 7. 验收时间线（真实生成台账，#16–#23）

原文把每次真跑的证据散在 `DESIGN.md` §9 的表格单元格与 §11 的正文里，越堆越长。**判据在 DESIGN，过程在这里**。
数据口径统一取自受管台账 `local-h3/state/tasks/*.json` + `local-h3/outputs/<ns>/`（不是凭回忆补的）：
- 台账跨度 = `deliveredAtMs - createdAtMs`（**含**交付落账，不等于模型推理耗时）；
- 产物 = 命名空间目录内那唯一一个文件，`sha` 取前 8 位，与事件 `output.backfilled` 对得上。

| # | 台账跨度 | gen | 选路 | 产物 size / sha256[:8] | 回流 |
| --- | --- | --- | --- | --- | --- |
| 16 | 2m36s | 1 | 单实例 `:8000` | 2,504,569 / `af644755` | — |
| 17 | 2m36s | 1 | 单实例 `:8000` | 4,654,127 / `bb0d6476` | `视频_8.mp4` |
| 18 | 2m38s | 1 | 单实例 `:8000` | 3,399,532 / `77a2b582` | `视频_9.mp4` |
| 19 | 2m41s | 2 | 三实例 `vram_free` → `:8000` | 3,517,569 / `8d8ac81b` | `视频_10.mp4` |
| 20 | 3m47s | 2 | 同上 → `:8000`（同一 shim 进程连跑） | 8,487,929 / `50c5877a` | `视频_11.mp4` |
| 21 | 2m41s | 3 | sidecar 钉死 `:8001` + `policy=fixed` | 4,011,519 / `ec2db13f` | `视频_12.mp4` |
| 22 | 2m56s | 4 | `route.selected{reason:"ws"}` → `:8001` | 4,400,855 / `dc5b1d10` | `视频_13.mp4` |
| 23 | 2m47s | 4 | `route.selected{reason:"graph", sig:"62c910c96c591421"}` → `:8001` | 4,168,601 / `d241bede` | `视频_14.mp4` |

八次全部 `phase=succeeded` + `terminalReason=published` + `deliveredAtMs` 非空，`ctl smoke` 逐次复核过。

**能从这张表读出来的**：
- 显存不是可用性判据。#21 提交前 `:8001` 只剩 1.06 GB free，照样跑通；跑完再探变成 22.38 GB（那 22.9 GB 是上一次模型的驻留，会被换出）。
- #22→#23 是**同流同卡**的直接证据：`vram_free` 排序本会把第二次挪去刚空出来的 `:8000`，实际按工作流签名留在了 `:8001`。
- **速度收益判不了**。跨度在 2m36s–3m47s 之间晃，#23（热）比 #22（冷）只快 9 s，比 #21（跨实例冷）还慢 6 s。
  远端排队、权重换入换出、成片大小（2.5 MB vs 8.5 MB）都在动，n=2 撑不起任何结论。
  要量化得固定提示词与档位、同一时段交替跑冷/热各若干次 —— 目前没做。
- `gen` 列就是受管 shim 的 `generation`：1→2 是 N1 部署、2→3 是 sidecar 重载、3→4 是 sticky 部署。
  一个 `gen` 会服务多次生成，所以事件归属必须按 `host_spawned` 那次 `start` 认（DESIGN §3.1）。

**本轮踩到的坑（结论已进代码，过程留在这里）**：
1. `set_value` 会把画布输入框里的 @节点 mention 压成纯文本（整段替换 contenteditable）→ 改走剪贴板 + `cmd+V`。
2. AX 点「发送」不触发 React 的 onClick（`AXPress` 与坐标点击都不产生 attempt）→ 真人等价路径是聚焦 + `key code 36`。
3. 枚举时「发送」必然是灰的（输入框为空），若在枚举阶段就要求它 enabled，真机上选择集永远为空 → 启用闸挪到粘贴之后。
4. AppleScript 里 `整数 & ","` 拼出的是 list 不是 text，坐标二次闸的字符串比较必假 —— 第一次真跑就是这么被自己拦下的。
5. `succeeded` 之后 `deliveredAtMs` 还要几秒才写（#19 因此被 `ctl generate` 误判 `delivered=False`）；同源问题还有 smoke 的「心跳 `backfilled` 峰值」，刚回写就读会得 0。
6. attempt 在飞时同一位置的按钮变成「处理中」，`pick_composers` 要求描述恰为「发送」→ 第二次提交在发现阶段就被拒。这不是工具失效，是产品没有并发入口。
