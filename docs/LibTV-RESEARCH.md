# LibTV 本机调研记录

> 调研日期：2026-12-27 · 提交路径于 2026-12-28 二次修正 · 状态：调研已收敛，H3 实现规格见 `LibTV-DESIGN.md`
> MiniMax Design 已分册：调研与现场记录见 `MINIMAX-DESIGN-RESEARCH.md`，规格见 `MINIMAX-DESIGN.md`
> 工作区：`~/Documents/Code/LibTV-Local-Proxy`
> 查法：远端/集群事实看 §3，逆向与四路输入结论看 §4.7，**逐次真跑台账统一看 §7**；
> 稳定契约与当前判据在 `LibTV-DESIGN.md`，本文保留过程与原始证据，不反向复制规格。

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
| 模型 | `search_models`、`download_model`（2027-01-02 复核：0.2.0 恰好 35 个 `@mcp.tool()`，早期判读的 `install_models`/`check_models` 不存在，是笔误） | `comfy models …` → **硬编码 `127.0.0.1:8188`，必须靠 `proxy.py` 转发** |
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
- **LibTV 侧直连 `/prompt`，不走 8787** —— 8787 是 MiniMax Design 那条产品线的入口，与本项目并行而非上下级，详见 `MINIMAX-DESIGN-RESEARCH.md` §1.3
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

> 以下是 2026-12-28 初次打通时的手工记录，**不是当前操作手册**。现在部署 shim 统一走
> `python3 ctl.py build`（含动态路径、备份和 0 running 闸门），见 `LibTV-DESIGN.md` §8.2；
> 不要直接照抄下面的固定版本路径和 `pkill`。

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

## 5. 后续仍开放的验证实验

- 伪造 `state/runtime.json`（schema 见本文「画布选本机 H3 模型：选择器逆向」末段），看能否把模型管理页从「补丁恒 ready」升级为自洽状态；触发条件见 `LibTV-DESIGN.md` §11.4。

已完成的实验不再在这里保留待办：多实例选路、实例亲和与并发回写见 `LibTV-DESIGN.md` §11.1–§11.2；
i2v / r2v / flf2v、视频/音频混合参考的实链结果见本文 §4.7。

## 6. MiniMax Design 兼容调研（已分册）

已拆到 **`MINIMAX-DESIGN-RESEARCH.md`**：§1 是原 6.0–6.6 的取证与决策现状，
§2 是 `design-session-binding` 现场调试全文（原 `debug-design-session-binding.md` 已并入）。
已落地的规格、运维入口与判据见 `MINIMAX-DESIGN.md`。**下文 §7 编号保持不变**，避免既有引用失效。

---

## 7. 验收时间线（真实生成台账，#16–#33）

原文把每次真跑的证据散在 `LibTV-DESIGN.md` §9 的表格单元格与 §11 的正文里，越堆越长。**判据在 `LibTV-DESIGN.md`，过程在这里**。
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
| 24 | 3m35s | 2 | `route.selected{reason:"graph", sig:"62c910c96c591421"}` → `:8001`；N5 流式回写首跑 | 3,678,246 / `9cb8c7ef` | `视频_15.mp4` |
| 25 | 2m35s | 1 | `route.selected{reason:"graph", sig:"62c910c96c591421"}` → `:8001`；1.1.22 首跑 | 3,357,126 / `a7c4d419` | `视频_16.mp4` |
| 26 | 2m38s | 2 | `route.selected{reason:"graph", sig:"62c910c96c591421"}` → `:8001`；N6a 节点缓存首跑 | 4,404,068 / `58ac74f9` | `视频_17.mp4` |
| 27 | 3m09s | 1 | `route.selected{reason:"graph", sig:"349682e890e45108"}` → `:8001`；N6a 缓存**命中**（`nodes.cache_hit{age_s:55774.4}`） | 3,990,741 / `e533ef6a` | `视频_18.mp4` |
| 28 | 5m32s | 2 | sidecar 钉死 `:8001` + `policy=fixed`；**full 权重首跑**（台账 `edition=full`，仍挂 Turbo） | 4,020,812 / `f0dd2c20` | `视频_19.mp4` |
| 29 | 7m53s | 3 | sidecar 钉死 `:8001` + `policy=fixed`（fixed 不探测 ⇒ 无 `route.selected`）；节点缓存命中 `age_s:10844` | 3,710,777 / `c5e26864` | `视频_20.mp4` |
| 30 | 7m52s | 3 | 同上、同一 shim 进程连跑；**#29 的同参数重复采样**（成因见下节「…+ 一次重复采样（#30）」） | 4,230,238 / `a7067a71` | `视频_21.mp4` |
| 31 | 9m23s | 4 | 同上；**full × r2v** 首跑（`minimax_h3_ref2va_bf16.safetensors` 66.28 GB 首次真加载） | 2,824,828 / `cce595fa` | `视频_22.mp4` |
| 32 | 2m38s | 5 | 同上；**full × r2v × Turbo**（4 步 LoRA）—— 矩阵最后一格 | 2,588,455 / `74520fb9` | `视频_23.mp4` |
| 33 | 3m20s | 6 | **删 sidecar 回默认三实例的证实跑**：`start{cluster:[:8000,:8001,:8002], policy:"vram_free"}` → `route.selected{reason:"graph", queued:0}` → `:8001`（`:8000` 仅 1.4 GB free 被排后）；lite × t2v | 2,601,884 / `a2cc5c1f` | `视频_24.mp4` |

十八次全部 `phase=succeeded` + `terminalReason=published` + `deliveredAtMs` 非空。十八次均跑过 `ctl smoke`；
#22/#23 当时因收尾单次 `h3-observation-failed` 被旧规则判 ❌，其余逐次通过，**#24–#33 为 0 提醒**
（#29–#33 每次九项全 ✅，判据见 `LibTV-DESIGN.md` §9）。
#26 启动时没有旧缓存，`nodes.fetched{source:"upstream",count:1403}`，bootstrap→nodes.fetched 约 2.29 s，
随后写入 0600 的 `shim-nodes.json`；那次没有命中，算不出提速。
2026-12-30 补齐三次连续 spawn 的对照（同一 `LibTV-P.app`、同一项目「试验项目」，`ts` 一律 UTC）：
- **命中**（#27 的 shim，pid 51536）：`nodes.cache_hit{count:1403, age_s:55774.4, ttl_s:86400}` →
  `nodes.fetched{source:"cache"}`；shim `start 22:53:02.253` → `attestation.sent 22:53:02.266` = **13 ms**；
  主进程 `Process Runtime lifecycle` 的 `spawned 22:53:02.129` → `ready 22:53:02.774` = **0.645 s**。
- **回源**（#26 的 shim，pid 50171）：`start 07:23:25.603` → `attestation.sent 07:23:27.898` = **2.295 s**；
  `spawned 07:23:25.480` → `ready 07:23:28.496` = **3.016 s**。
- **反向对照**（#28 的 shim，pid 53424）：sidecar 把集群改成单台 → `nodes.cache_invalid{reason:"fingerprint"}` →
  `nodes.fetched{source:"upstream",count:1404}`（2.26 s），`spawned 22:58:32.253` → `ready 22:58:34.842` = **2.589 s**；
  换集群不借旧列表，指纹判据成立。
- **反向的第二例**（#33 的 shim，pid 91314）：删掉 sidecar 回到内置三实例 →
  `start{policy:"vram_free", cluster:["…:8000","…:8001","…:8002"]}` → `nodes.cache_invalid{reason:"fingerprint"}` →
  `nodes.fetched{source:"upstream",count:1403}`（`start 06:55:24` → `nodes.fetched 06:55:27` = 3 s）。
  ⇒ 指纹判据是**双向**的：`1404`（钉死单机）与 `1403`（三实例）互不借用；`route.selected` 也随之恢复
  ——`policy=fixed` 时 shim 不发选路事件，#28–#32 的台账窗口里查不到它属预期，不是丢日志。
`attestation.built` 在 #26/#27 都是 31,201 B / 1403 节点（#28 是 31,222 B / 1404，远端自己多了一个节点）
⇒ 缓存不改变凭证内容。省下的只有 `/object_info` 那一趟：这两次它 2.3 s，历史最慢 25.7 s，
所以「3.0 s → 0.65 s」是这一对的实测差，不是稳定收益。
同日补查确认 #26 本身就是 Turbo 真跑，无需新增 attempt：台账 `request.turbo=true`，从 `:8001` 的
`/history/35dac5c7-23e8-48e7-931a-4857624516f0` 读回原始 graph，`140:139 PrimitiveBoolean=true`
同时选择模型与步数两个开关；`140:134` 挂载
`minimax_h3_fl2v_turbo_8step_v1.0_comfyui_bf16.safetensors`（strength=1.0），
`140:136` 的 true 分支为 `140:138 PrimitiveInt=8`（false 分支 `140:137=20`），
`BasicScheduler.steps` 接 `140:136`。界面上未见独立 Turbo 开关，但 Agent 提交路径确实携带该字段；
补查后复跑 `smoke --attempt 26 --since 4h` 仍为 0 提醒。
严格豁免落地后，#22/#23 以 `smoke --attempt N --since 30d` 复跑均为 exit 0，仅主进程检查保留 1 项 WARN；
口径见 `LibTV-DESIGN.md` §7、§9 与 §12 的已收口结论。

full 最小权重下载（不是生成 attempt）：2026-12-29 17:08–18:34 经专用密钥 SSH 到 `lenovo@10.203.3.52`，
直接在远端共享模型目录运行 `curl -C -`，两个文件并行下载到 `.part`，随后 `Get-FileHash` 全量校验并同卷改名。
fl2va 为 66,280,487,368 B，SHA-256 `907d4add438438ec1544f5240c3b38532ed934fe6be75677a6bbda2a6fdd6182`；
BF16 文本编码器为 51,506,295,256 B，SHA-256
`600d567f6a9629c8574e8e7041b199bdd9c59a986afa7906910a81919610607d`，均与 LibTV artifact catalog 一致。
完成后三台 `/object_info` 均在 `UNETLoader`/`DiffusionModelSelector`/`DiffusionModelLoaderKJ` 看到 fl2va，
在 `CLIPLoader`/`DualCLIPLoader`/`TripleCLIPLoader` 等看到文本编码器；没有重启远端进程。
坑：较长的 PowerShell `-EncodedCommand` 被远端以「命令行太长」拒绝，多行脚本经 stdin 又只执行了开头；
改成 ssh 传一条直接调用 `curl.exe` 的短命令后正常，等待进程退出再校验的脚本可正常执行。

full 第三件 `minimax_h3_ref2va_bf16.safetensors`（同样不是生成 attempt）：单连接 `curl -C -` 被**按连接限速**
（实测约 2.5 MiB/s），跑到 20:22:14 停在 19,063,414,784 B 后连接以 `curl_exit 255` 断开。保留该前缀，
把剩余 47,217,072,584 B 切成 8 段（每段 5,902,134,073 B，绝对 range 起点 19063414784 / 24965548857 /
30867682930 / 36769817003 / 42671951076 / 48574085149 / 54476219222 / 60378353295，末段止于 66280487367），
用 `curl -r <from>-<to>` 并行下到同目录的 `_ref2va_segN.bin`；`download.liblib.art` 对 range 请求回 206，
分段可行。20:45–20:46 八段全部 exit 0、长度精确，合并任务按序 append 到 `.part` → 核对总长 → 改名 → 删分段，
20:53:50 落定 `minimax_h3_ref2va_bf16.safetensors` = 66,280,487,368 B。
SHA-256 由**合并之后独立再跑一次** `Get-FileHash` 得到
`e32c54c1a7b4f5f397f195cea267ccb18806303bb665678c4bee60953bdf3026`，与 catalog 一致（不拿脚本自证当结论）。
三台 `/models/diffusion_models` 与 `/object_info/UNETLoader` 都能枚举该文件，`minimax_h3_fl2va_bf16` 同时在列；
仍然没有重启远端。清理后 C: 空闲 191,158,206,464 B（178.0 GiB）。

### full 档位首次真跑（2026-12-30，#28）

做法：`local-h3/shim-upstream.json` 写
`{"upstreams":[{"host":"10.203.3.52","port":8001}],"policy":"fixed","debug_dir":"/tmp/h3_probe_full"}`
（把 full 钉在一张卡上，顺带把上游 dump 开到一个**新目录**，别覆盖 `/tmp/h3_probe` 的契约 fixture），
`python3 ctl.py down --shim` 重载（0 running 才放行），再 `ctl generate`，提示词里写死「档位=full（quality 传 full）」。
新的 shim（pid 53424）在 `start` 事件里回显 `upstreams=["10.203.3.52:8001"] policy=fixed`，
`bootstrap generation=2` —— 主进程在 pkill 后自己重 spawn，generation 递增，符合 §3.1。

档位判据两条独立来源，都指到 full：
- 台账 `request`：`edition=full`、`capability=t2v`、`turbo=true`；
- 上游 history 的原始 graph（`/tmp/h3_probe_full/history-*.json` 的 `prompt` 元组，与 `prompt.json` 一致）：
  `140:127 UNETLoader=minimax_h3_fl2va_bf16.safetensors`、`140:128 CLIPLoader=qwen3vl_32b_minimax_h3_bf16.safetensors`，
  VAE 仍是 `minimax_h3_video_vae_fp16.safetensors` / `minimax_h3_audio_vae_fp32.safetensors`；
  Turbo 分支仍开着（`140:139 PrimitiveBoolean=true` → `140:134 LoraLoaderModelOnly=…turbo_8step…` + `140:136=8` 步）。
  ⇒ 这一跑是 **full 权重 + Turbo 8 步 t2v**，不是「非 Turbo 的 full」。

结果：跨度 5m32s（同日 lite #27 是 3m09s），1312×736 / 124 帧 / 24 fps，产物 4,020,812 B
（`sha256[:8]=f0dd2c20`，0600 / nlink=1 / 命名空间目录内唯一），回流 `视频_19.mp4` 同 sha；
`smoke --attempt 28 --since 4h` 九项全 ✅、0 提醒。`:8001` 提交前 22.4 GB free、跑完再探仍 22.4 GB
（full 三件换入换出，跟 #21 那次「低 free ≠ 不可用」是同一现象的另一面）。
24 GB 的 4090 跑 full 没 OOM，但**只跑了一次**，别据此说「full 在 4090 上稳」。

当时（#28 之后）列为「仍未跑到」的格子，同一天内全部补齐 ✅：full × 非 Turbo = **#29**（#30 是它的重复采样）、
full × r2v = **#31**、full × r2v × Turbo = **#32**；`PrimitiveInt` 的 true/false 两条步数分支也各验过
（#28 走 true → 8 步、#29/#31 走 false → 20 步、#32 走 true → 4 步，见下面三节的 graph 节点表）。
**Lite 与 full 的画质对比仍未做**——肉眼不算判据，真要做得先定可复核的口径（`LibTV-DESIGN.md` §11.10）。
sidecar 跑完已删除，下一次 spawn 会因指纹不符再回源一次，属预期。

并发实测的坑（下次直接照做）：
- 聚合吞吐**波动很大**：同一批 8 段，两次 60 s/10 min 采样分别折算 34.7 MiB/s 与 ~9 MiB/s，
  所以「并行能加速」成立、「多少分钟下完」不能承诺；限速在 CDN 每连接上，不是本机带宽。
- 分段文件放模型目录里不会被 ComfyUI 枚举（按扩展名过滤），但**必须确认删除**，否则留下 47 GB 垃圾。
- 包装 ssh 的 Python 脚本若用文本模式 `subprocess.run`，PowerShell 的中文报错是 GBK，
  会在 `stderr` 解码时抛 `UnicodeDecodeError: 0xd5`（合并脚本因此在最后一步 exit 1，**合并本身已成功**）；
  取输出要用 bytes 或 `errors="replace"`，或者干脆 ssh 单条命令直出。
- stdout 不是 tty 时 Python 的 `print` 全缓冲，脚本崩溃即**丢掉全部进度输出**（日志只剩 traceback）；
  长流程要 `flush=True`，否则事后无法判断走到哪一步。

### full × 非 Turbo（standard 20 步，2026-12-30，#29）

上一节的 sidecar 保留（`policy=fixed` 钉 `:8001`，本轮没开 `debug_dir`），主进程新 spawn pid 18199，
`start` 事件回显 `cluster=["10.203.3.52:8001"] policy=fixed`、`generation=3`（递增符合 §3.1）。

画布侧的前置坑（这次才暴露）：LibTV 停在**首页标签**时 `ctl generate` 直接拒——「没找到描述含
「输入 @ 引用节点」的输入框」，因为首页那个输入框的描述是「说出你的创意…」。切标签页试了
`perform action "AXPress"`、`AXPick`、把 `AXSelected` 写 `true`：**三种都返回成功但视图不变**
（`AXSelected` 仍是 `false`）——Chromium 里那类 React 绑 `pointerdown` 的控件不认辅助功能合成点击。
能用的是 CoreGraphics 真指针事件（`osascript -l JavaScript` + `CGEventPost(kCGHIDEventTap, …)`，
`/tmp/h3_click.js`；`JXA` 里没有 `USleep`，用 `$.NSThread.sleepForTimeInterval`）。切过去后输入框
= text area @1258,845 342×64、发送 = 24×24 按钮 @1574,921（枚举时空输入是灰的，贴上台词才亮），
`ctl generate` 的几何配对照常工作。

档位与分支的判据（**从上游运行队列直接读原始 graph**，`/queue` 的运行项 `[_, prompt_id, graph, …]`，
比等 history 更及时）：`prompt_id=ce3850cc-7953-4644-be3e-f3ad2dd93e4d`，15 个节点，
`UNETLoader=minimax_h3_fl2va_bf16.safetensors`、`CLIPLoader=qwen3vl_32b_minimax_h3_bf16.safetensors`、
VAE 仍是 video fp16 / audio fp32，**没有 `LoraLoaderModelOnly`、没有 `ComfySwitchNode`、没有
`PrimitiveBoolean`** —— Turbo 关闭时 LibTV 把整条开关分支连节点一起剪掉，`BasicScheduler.steps`
直连 `140:137 PrimitiveInt=20`。对照 #28 的 graph（20 节点，`PrimitiveBoolean=true` →
`140:134 LoraLoaderModelOnly=minimax_h3_fl2v_turbo_8step_v1.0_comfyui_bf16.safetensors`、
`140:136` → `140:138 PrimitiveInt=8`，`on_false` 挂着 20）：
⇒ **Turbo 切的不是模型名，而是「挂不挂 LoRA + 8 步还是 20 步」，且会改变图的节点数**（15 vs 20），
不改 graph 的红线在这两种形态下都照样成立（我们只是转发）。
顺带更正旧写法：frame Turbo 那条是 **8 步**（LoRA 文件名里就写着 `8step`），别写成 4 步；
4 步只属于 r2v 的 `minimax_h3_ref2v_turbo_…_4step`（#14 实证）。

台账与产物：ordinal 29、`edition=full`、`turbo=false`、`capability=t2v`、`referenceNodes` 全空、
节点 `v-JMn1KgAPoL`（画布与项目同 #28，节点是新开的），16:9 / 736p / 5s / 1312×736 / 124 帧；
跨度 09:59:18→10:07:12 = **7m54s**（#28 Turbo 8 步为 5m32s，同日 lite #27 为 3m09s）。
产物 `outputs/f8f23524…/video_00001_.mp4` 3,710,777 B、0600、nlink=1、命名空间目录内唯一，
`sha256[:8]=c5e26864`，回流 `resources/视频_20.mp4` 同 sha；
`smoke --attempt 29 --since 60m` 九项全 ✅、0 提醒（跑判前已过过一个心跳周期）。
矩阵剩下的两格（full × r2v、full 档下的 r2v Turbo）都卡在同一个前置：要在目标视频节点上挂 ≥2 张参考图，
而挂参考只有节点 composer 的「上传 → 本地上传」（`ctl generate` 只能贴文本，没有可重放入口）。
**这条前置下一节被推翻了**：r2v 只要 1 张参考，且参考可以是画布上已有的素材节点。

### full × r2v（standard 20 步，2026-12-30，#31）+ 一次重复采样（#30）

先记账：`#29` 之后**同一条 `ctl generate` 又被跑了一遍**（`h3_gen_cell1.log` 开头那行的基线已经写着 `#29`），
于是有了 **#30** —— 那次不是计划内的样本，等于一次同参数重复采样。顺带纠正我此前写下的归因：
当时真正报错的两轮（`h3_gen_cell2.log`）是在**枚举阶段**就 Refused（「没找到画布 Agent 输入框」），
`submit` 那一步根本没执行 → **那两次确实没提交**。所以「找不到输入框」≠「已经提交」这个担心，
实际落在另一处：提交返回 `OK pasted=yes send=enabled cleared=yes` 而台账没有新 attempt（见下文的 Agent 拒绝）。
判提交过没有只认台账 `ordinal`：枚举失败必然没提交（Refused 在按 Return 之前），重跑一条**已经提交成功**的命令才会多跑一次卡。
#30 反而成了同参数重复采样：`edition=full`、`turbo=false`、`capability=t2v`、1312×736/124 帧，
跨度 **472 s**（#29 为 474 s），产物 4,230,238 B `sha256[:8]=a7067a71`、0600、nlink=1、目录内唯一，
回流 `resources/视频_21.mp4`；`smoke --attempt 30 --since 60m` 九项全 ✅、0 提醒。

`@` 引用探针（只探不提交）：真按键 `@`（`keystroke "2" using shift down`）后输入框 `value` 仍是空，
弹出层在辅助功能树里没有任何候选 —— 属于「没观察到」，不是「确认不存在」。既然画布上本来就躺着素材节点，
这条路可以直接放弃：让**画布 Agent** 自己去接参考。

两个此前记错的事实（都在这轮才掰回来）：

1. 台账里参考素材的键路径是 `request.nodeSettings.referenceNodes`（不是 `request.referenceNodes`）；
   我第一次扫错路径，把 #14/#15 读成「refs 全空」——它们其实挂着 1 图 + 1 视频。
2. **r2v 不需要 ≥2 张参考**：#31 只有 1 张图参考就跑成 r2v。§11.3 的「2 图 → r2v/flf2v 自选」讲的是
   两图时能力会二选一，不是 r2v 的门槛。

画布状态的坑：旧节点 `v-6gEjSr1qrj`（「视频节点 1」，#14/#15 那个）现在既跑不了 full 也接不上参考——
它的参考图与参考视频**已被从画布移除**（画布 Agent 报告，非本轮操作所为），且 **lite 档建的节点不能就地换档位**
（Agent 明确拒绝在旧节点上跑满血）。所以满血 r2v 只能**新建节点**，参考用画布上现存的「橘猫望窗图」。

判据仍从上游原始 graph 读（`GET :8001/queue` 运行项 index 2）：`prompt_id=6557250c-70da-459c-ab00-7f4ca3bc2b89`，
**16 节点**，`UNETLoader=minimax_h3_ref2va_bf16.safetensors`（此前没人真跑过的 66.3 GB 满血 r2v 权重）、
`CLIPLoader=qwen3vl_32b_minimax_h3_bf16.safetensors`、VAE 同前，**无 `LoraLoaderModelOnly` / 无开关分支**，
`BasicScheduler.steps ← PrimitiveInt=20`；参考接线是
`MiniMaxH3ReferenceToVideo.ref_images.ref_image_0 ← LoadImage h3-9780f55f-….jpg`。
与 #29 的 graph 按 `class_type` 做差集：满血 t2v 的 `MiniMaxH3ImageToVideo` 换成
`MiniMaxH3ReferenceToVideo` + `LoadImage`，其余 14 个节点完全一致 —— 这就是 t2v→r2v 在图上的全部差异。
（顺带一条：`MiniMaxH3ReferenceToVideo.prompt` 里被主进程拼进了「参考素材：<Picture 1> 是橘猫望窗图，取其…」，
这段描述是它组装的，我们没动 graph。）
节点键的形态两次不同：#29/#28 是 `140:127` 这种带组前缀的键，#31/#32 是裸 `127` —— 抓 graph 时按
`int(k.split(':')[-1])` 排序才不会因为一种形态抛 `ValueError`。

权重占用与显存：钉死 `:8001`（`policy=fixed`）后跑动期间 `free=0.2/24.0 GB`，跑完回到 22.4 GB ——
「`vram_free` 低≠不能用」在 66 GB 级权重上同样成立；`/upload` 的 fan-out 在 fixed 下只打 1 台（`uploads=1`）。

台账与产物：ordinal 31、`edition=full`、`turbo=false`、`capability=r2v`、节点 `v-klODFxo4bv`（新建）、
1312×736 / 124 帧；`runtimeGeneration=4`（主进程为这次生成重新 spawn，shim pid 33548；#29/#30 是 gen=3）；
跨度 10:42:56→10:52:20 = **563 s（9m23s）**，比满血 t2v 的 7m54s 慢约 1.5 min。
产物 `outputs/012d4735…/video_00001_.mp4` 2,824,828 B、`sha256[:8]=cce595fa`、0600、nlink=1、目录内唯一，
回流 `resources/视频_22.mp4`；`smoke --attempt 31 --since 45m` 九项全 ✅、0 提醒。

两条 `ctl explain` 的**预期噪声**（长跑满血时别当故障）：

- 「attempt … 已 532s 无进度（phase=running, encoding 6%）」：台账的 `lastProgressStage/Percent` 只在远端
  写出 history 之前推进，满血档十几分钟不变是常态。
- 「上传素材被丢弃（asset 不完整）」：证据是 `upload.normalized {asset_dropped:["preview_url"]}`，
  上游 `/upload` 多带的是 `preview_url`（预览字段），剥掉是正常归一化，不是参考丢失。

### full × r2v × Turbo（4 步 LoRA，2026-12-30，#32）—— 矩阵最后一格

同一条参考链（画布现存的橘猫望窗图）、同一个提示词族，只把 `turbo` 说成打开；画布 Agent 又新建了节点
`v-TJWkMX3nw8`（不在旧节点上改档位，见上一节）。台账：ordinal 32、`edition=full`、`turbo=true`、
`capability=r2v`、`runtimeGeneration=5`（主进程为这次生成再 spawn，shim pid 38627）。

上游 graph（`prompt_id=ec4ad15a-0b31-40ec-82c9-1fb8a76babc5`，**21 节点**）就是 §11.3 那张开关表的满血 r2v 形态：

```
127 UNETLoader      = minimax_h3_ref2va_bf16.safetensors      ← 基座仍是满血 r2v，不被 Turbo 换名
128 CLIPLoader      = qwen3vl_32b_minimax_h3_bf16.safetensors
146 PrimitiveBoolean = true
141 ComfySwitchNode  on_true=145 / on_false=127                ← 模型侧：挂 LoRA 还是裸基座
145 LoraLoaderModelOnly = minimax_h3_ref2v_turbo_4step_v0.1_comfyui_bf16.safetensors, strength 1.0
142 ComfySwitchNode  on_true=144 / on_false=143                ← 步数侧：4 或 20
144 PrimitiveInt = 4      143 PrimitiveInt = 20
136 MiniMaxH3ReferenceToVideo.ref_images.ref_image_0 ← 137 LoadImage h3-7001d8db-….jpg
```

对照 #31（同档位、Turbo 关，16 节点、`PrimitiveInt=20`、无 LoRA/无开关）⇒ 满血 r2v 的 Turbo 分支
**加的正是那 5 个节点**（`141/142/145/146` + `144`），与 frame 那条（#28 20 节点 vs #29 15 节点）结构同构。
每次 attempt 都会把同一张画布素材**重新上传**一遍（#31 是 `h3-9780f55f….jpg`、#32 是 `h3-7001d8db….jpg`），
不是复用上一次的 input 文件 —— §3.8 的 `/upload` fan-out 与「撞名即改名」那条判据在 r2v 路径上是常态在跑的。
注意 LoRA 名是 `minimax_h3_ref2v_turbo_4step_v0.1_comfyui_bf16`，而 #14（lite 档）当时记的是
`minimax_h3_ref2v_turbo_stepsv2_4step` —— 满血图钉的是 `4step_v0.1` 这个文件名（以 graph 为准，
覆盖范围见 §3.8 的映射表）。

时间：10:57:24 受理 → 11:00:03 交付 = **158 s**（同素材同分辨率下：#31 满血 r2v 20 步 563 s、
#30 满血 t2v 20 步 472 s）。4 步把采样砍掉的同时整条链路也短了 —— 台账 `phase=succeeded` 与
`deliveredAtMs` 这次只差 3 s。产物 `outputs/3bf3cb69…/video_00001_.mp4` 2,588,455 B、
`sha256[:8]=74520fb9`、0600、nlink=1、目录内唯一，回流 `resources/视频_23.mp4`；
`smoke --attempt 32 --since 30m` 九项全 ✅、0 提醒。

⇒ **§11.10 的 full 矩阵到此跑齐**（t2v×Turbo #28、t2v×standard #29 + 重复采样 #30、r2v×standard #31、
r2v×Turbo #32），且都是在钉死 `:8001` 的单实例下跑完 66 GB 级满血权重，没有加显存地板、没有改 graph。

### full 档位在 LibTV 里到底可不可达（2026-12-29 静态判定，未提交任何 full attempt）

问的是「graph 会不会引用 full 文件名」——不改 graph 是红线，我们不能自己造名字。做法：
从 `vendor/app.asar.orig` 归档里**按 asar header 直接取文件**（别去 Read/Grep `.unpacked` 符号链接，TCC），
落到 `/tmp/h3_probe/asar/` 再查。header 解析：`uint32@4` = header pickle 长度、`uint32@12` = JSON 字符串长度、
JSON 从偏移 16 起、数据基址 `base = 8 + uint32@4`（首次按 8/12 猜偏移会 `JSONDecodeError`）。

读出来的事实（判据已进 DESIGN §3.9 / §11.10）：

- artifact 组是**六组**而非四组：`h3-{lite,full}-{frame,reference,text-encoder}` + `h3-common-vaes` +
  `h3-turbo-{frame,reference}`；full 三件的 size/sha256 与 12-29 下载校验值逐字节一致。
- 选档函数 `Gs(edition, capability, turbo)`：`unet = r2v ? reference : frame`，VAE 恒定，只有 turbo 为真才挂 LoRA
  ⇒ 档位只换三件模型组。
- 提交 schema `edition: Z._enum(["lite","full"])`；画布 Agent 工具入参名是 **`quality`**，
  `node_key` 与 `quality` 同时省略时 `Yb()` 会按两档 stage 排名（`ready:3 / starting:2 / installed-stopped:1`）
  **自动改档** → 真跑必须在指令里写死档位，别默认自己选的就是它。
- 闸：`queryEnvironment` 的 stage 取决于 `runtime.ready && models.ready`，而 `inspectModels(selection)`
  **按档位感知**；stage 不在 `{ready, starting, installed-stopped}` 就直接 `throw new Error(stage)`。
  我方靠补丁 `G4 Ue runtime inspect -> ready` / `G4 De model inspect -> ready` 绕过 —— 这也是受管 `models/`
  空目录却能跑通 lite 的原因，full 同理不会被要求先下载 171 GiB。
- 顺带确认 vendor 侧漂移：当前归档是 **1.1.22-1350**（12-29 14:24 抓），chunk 名已是
  `model-license-consent-store-BfLebLoa.js` / `local-h3-startup-dependencies-C6dzYXlj.js`（另见下文「本轮踩到的坑」#9），
  `python3 patch/verify_patch.py` 对 `build/app.asar.patched` 11 针全 PATCHED、无漂移。

### 上游入口对比：局域网口 vs 公网口（2026-12-30 实测）

只读探测 `/system_stats`、`/queue`、`/object_info`，**交替采样**避免时段偏置（脚本 `/tmp/h3_probe/bench.py`）。

先确认「两个地址是不是同一实例」：`vram_free=1,486,963,144`、`torch_vram_free=16,859,592`、
`/system_stats` 1837 B、`/object_info` 3,419,116 B **四项完全一致** ⇒ 同一台 Windows 宿主的两个入口。

| 指标 | `10.203.3.52:8000` | `121.17.49.99:8000` |
| --- | --- | --- |
| TCP 连接 ×6 | 72–133 ms，0 失败 | 70–111 ms，0 失败 |
| ICMP | 通，avg 81.6 ms（σ 15.3） | **100% 丢包**（端口仍可用） |
| `/system_stats` ×30 | p50 159 / p95 239 / max 284 ms，CV 0.179 | p50 176 / p95 226 / max 235 ms，CV 0.128 |
| `/queue` ×12 | p50 151 ms，0 失败 | p50 182 ms，0 失败 |
| **`/object_info` 3.26 MiB ×3** | 2.05 / 2.53 / 2.60 s ⇒ **1.25–1.59 MiB/s** | 4.63 / 5.30 / 6.45 s ⇒ 0.51–0.70 MiB/s |

判读（结论已进 DESIGN §8.3）：

- **唯一可复现的差异在大响应**：三轮交替无一交叉，内网口快 2.4 倍。小请求那 30 个样本里公网 CV 反而更低，
  属噪声——别拿它翻案（同一天早一轮里内网口还出过一次 464 ms 长尾，两边都只是抖动）。
- 60 次采样两边都 0 失败，稳定性没有可判别的差别。
- **测量前提要写清**：当时本机到 `10.203.3.52` 的 RTT 是 80 ms，说明机器**不在同一局域网**（真局域网应 <5 ms）。
  这轮比的是「同一实例两个入口在眼下这条路径上」，不是严格的局域网 vs 公网；回到局域网内内网口只会更占优。
- ICMP 被过滤是防火墙/NAT 常见策略，`ping` 不通不代表服务不可用；我方链路（shim / proxy / `ctl`）全走 TCP，
  从不 `ping`，所以它既不是故障证据也不是优势证据。
- 公网口 = 无认证 ComfyUI 暴露在公网（`/prompt`、`/free`、`/upload`、`/history` 全开放）。这是**不用它当默认**的
  主要理由，性能只是次要理由。

**能从这张表读出来的**（指上面的 attempt 台账，不是上面那两节）：

- 显存不是可用性判据。#21 提交前 `:8001` 只剩 1.06 GB free，照样跑通；跑完再探变成 22.38 GB（那 22.9 GB 是上一次模型的驻留，会被换出）。
- #22→#23 是**同流同卡**的直接证据：`vram_free` 排序本会把第二次挪去刚空出来的 `:8000`，实际按工作流签名留在了 `:8001`。
- **速度收益判不了**。跨度在 2m36s–3m47s 之间晃，#23 比 #22 只快 9 s，比 #21 还慢 6 s。
  三次都落在 `:8001`，且没有独立的权重温度证据，因此不能把 #21/#22 直接标成「冷」、#23 标成「热」。
  远端排队、权重换入换出、成片大小（2.5 MB vs 8.5 MB）都在动，n=2 撑不起任何结论。
  要量化得固定提示词与档位、同一时段交替跑冷/热各若干次 —— 目前没做。
- `gen` 列就是受管 shim 的 `generation`：1→2 是 N1 部署、2→3 是 sidecar 重载、3→4 是 sticky 部署。
  一个 `gen` 会服务多次生成，所以事件归属必须按 `host_spawned` 那次 `start` 认（LibTV-DESIGN §3.1）。

**本轮踩到的坑（结论已进代码，过程留在这里）**：
1. `set_value` 会把画布输入框里的 @节点 mention 压成纯文本（整段替换 contenteditable）→ 改走剪贴板 + `cmd+V`。
2. AX 点「发送」不触发 React 的 onClick（`AXPress` 与坐标点击都不产生 attempt）→ 真人等价路径是聚焦 + `key code 36`。
3. 枚举时「发送」必然是灰的（输入框为空），若在枚举阶段就要求它 enabled，真机上选择集永远为空 → 启用闸挪到粘贴之后。
4. AppleScript 里 `整数 & ","` 拼出的是 list 不是 text，坐标二次闸的字符串比较必假 —— 第一次真跑就是这么被自己拦下的。
5. `succeeded` 之后 `deliveredAtMs` 还要几秒才写（#19 因此被 `ctl generate` 误判 `delivered=False`）；同源问题还有 smoke 的「心跳 `backfilled` 峰值」，刚回写就读会得 0。
6. attempt 在飞时同一位置的按钮变成「处理中」，`pick_composers` 要求描述恰为「发送」→ 第二次提交在发现阶段就被拒。这不是工具失效，是产品没有并发入口。
7. #24 前的 AX 快速 walk 漏了画布发送按钮，`entire contents` 能找到；整窗回退路径用 `e<N>`。发送按钮恰好是最后一个元素时，空 `value` 的尾 tab 被 `.strip()` 删掉会让第 9 列丢失 → 输出只去 `\r\n`。
8. 首次粘贴返回 `paste_missing val=`，此时尚无新 attempt；用 Computer Use 真实点击一次编辑器后重跑即成功。AX `focused=yes` 不等于 React 已拿到原生粘贴焦点。
9. #25 前的 1.1.22 升级中，更新器先在 13:05 `staging-failed`，后于 14:23 以 `update-install` 正常退出并把 `/Applications` 升到 1.1.22；实测 `/tmp/LibTV-P.app` 的补丁 asar 未被覆盖。新版主 chunk 改名为 `model-license-consent-store-BfLebLoa.js` / `local-h3-startup-dependencies-C6dzYXlj.js`；Web 门禁的 `nM` 已变成仅 `win32`，macOS 允许列表是 `nP`，不能只认旧 NEW 文本。
10. 首页的项目卡片**点不开**：卡片是 React 鼠标事件，AX 只暴露 `AXShowMenu` / `AXScrollToVisible`，没有 `AXPress`；System Events 的 `click at {x,y}`（含双击）与侧栏 `pop up button` 的 `AXPress` 都不产生跳转。⇒ 画布必须由人点开（`ctl generate` 的前置条件），别再花时间试坐标点击；`pick_composers` 找不到「输入 @ 引用节点」就是首页态，不是工具坏了。
11. `ctl down --shim` 顺手把通路 2 的 LaunchAgent 也 `bootout` 了（8188/8189/8190 一起释放）。重载 shim 之后要 `launchctl bootstrap gui/501 ~/Library/LaunchAgents/com.libtv.h3-proxy.plist` 恢复常驻；只跑 `ctl up` 会让端口在听但服务仍是 booted-out 状态，重启机器就丢。

### 1.1.23：AX `key code 36` 提交失灵与 CGEvent 兜底（2027-01-02，#34/#35）

1.1.23 升级后 `ctl generate` 卡死在「粘贴成功但没提交」：submit 报 `send=enabled cleared=no`，
台账不出现新 attempt。对照实验（attempt #34）：同一输入框、同一段文本，JXA `CGEventPost(kCGHIDEventTap)`
真指针点击「发送」中心（@1574,921 24×24 → 中心 1586,933）**立即提交成功**；而 AppleScript 的
`key code 36` 无论怎么按都不触发。这与 §7 坑 2（≤1.1.22：AX 点「发送」无效、只认 Return）**正好反转**
——Chromium/React 侧对合成事件的接受路径随版本变了，两条通道各自失效一半。

修法（已固化在 `ctl.py do_generate`，保守分级，每步之后都查台账，绝不盲连点）：
1. submit 的 OK 行新增 `sendGeom=x,y,w,h`（「发送」按钮几何，AppleScript 现场读），Python 侧换算中心。
2. `cleared=no` 时先给原 AX Return 一个 8 s 落地宽限（可能只是慢）。
3. 未落地 → `/tmp/h3_generate_key_return.js`：CGEvent 键盘 down+up 配对发 Return（键码 36），按下前先把鼠标
   move 回按钮中心（焦点仍在输入框，move 不会夺走）。
4. 仍未落地 → 复用 `h3_generate_click.js` 真指针点击发送中心。
5. 三步都没让 `ordinal > 基线` → Refused，提示多半是画布 Agent 在反问/拒绝而非通道失灵，并截
   `/tmp/h3_generate_fallback.png` 留证（兜底路径文本未被 Return 清空，需人工确认只提交了一次）。

验证：#34 由手工真指针点击提交（修复动因）；修复后台账驱动的单测覆盖三条兜底分支（key 落地 / click 落地 /
全不落拒断）；#35 起 1.1.23 上 `ctl generate` 主路径 `cleared=yes` 直接成功（本轮 AX Return 又有效了——
合成键盘事件是否生效本身就不稳定，所以兜底层必须常驻，不能因为一次成功就删）。

### 公网口只认自己的 Host（2027-01-02 实测）

切 `wan` 档案后通路 2 的裸转发器（原样透传 `Host: 127.0.0.1:8188`）被公网口直接复位：
`curl -H 'Host: 127.0.0.1:8188' http://121.17.49.99:8000/system_stats` → `Recv failure: Connection reset by peer`；
同一时刻 `Host: 10.203.3.52:8000` 或默认 Host 都是 200（两口同一台机器，局域网口不挑）。
是 Design 内置 agent 在补「深灰背景人像」时先就地改了 `local-h3/proxy/proxy.py` 并重启通路 2；
我方按仓库风格回写 `runtime/proxy.py`（`rewrite_request` + pump 首包缓冲）并 `ctl.py install-service --force` 收口。
契约见 LibTV-DESIGN D10，测试锁在 `tests/test_proxy.py`。

### 通路 2 冒烟：models 族失败形态真跑（2027-01-02，§9 表最后缺口收口）

目的：固化「`proxy.py` 未起时 models 族是什么失败形态」，给 doctor/explain 的失效表一个可引用的真实样例。
models 族无 `--host/--port`（`resolve_target(where=...)` 只收 `--where`），无法旁路 8188，
必须真停 proxy 抓——已获用户授权（方案 A）。

**取证环境**（全部隔离，不碰生产插件状态）：`canda/plugins/cache/public/comfyui/0.2.0/` 是只读 bundle，
`bin/server.py` 运行时才解包 `runtime/comfy-local-mcp-0.2.0.zip` → `source`、`runtime/vendor-py313.zip` → `vendor`。
引擎是 Mach-O 单文件 `engine/comfy`（1.6 MB，comfy-cli 1.12.0），跑它要三个环境变量，缺一不可：
`CANDA_PRODUCT_PYTHON` 指向 hub 的 python3.12（**本机 3.9 跑不了**——vendor 的 urllib3 用 `bytes | str` 语法，
直跑报 `TypeError: unsupported operand type(s) for |`）、`PYTHONPATH=<vendor 解包目录>`（缺了报
`No module named comfy_cli`）、`HOME` 重定向到 /tmp 隔离目录（缺了会读写生产 comfy-cli 状态；
重定向后 `COMFY_BIN` 里的 `$HOME/...` 会失效，必须写 `/Users/szd/...` 绝对路径）。
另设 `DO_NOT_TRACK=1` 关遥测。解包副本在 `/tmp/canda-comfy-smoke.kLxq/`（路径记在 `/tmp/canda_comfy_smoke_dir.txt`）。

顺手复核工具表：0.2.0 恰好 35 个 `@mcp.tool()`，models 族只有 `search_models`（query/folder/双空三模式 →
`comfy models search --text` / `list-folder` / `list-folders`）与 `download_model`（走的是**单数** `comfy model download`）。
早期判读写进 RESEARCH §2 工具表的 `install_models`/`check_models` 不存在，已当笔误改正。

**真跑序列**（生产同形态命令 `"$COMFY_BIN" --json --where local models <子命令>`）：

1. 成功基线（proxy 在跑 pid 83647，`exit 0`）：
   `{"schema":"envelope/1","type":"envelope","ok":true,"command":"models list-folders","version":"1.12.0",
     "data":{"mode":"local","url":"http://127.0.0.1:8188/models","count":43,"folders":[…]}}` ——
   wan 档案下经 8188→121.17.49.99:8000 拿到远端真实 `/models`。
2. `python3 ctl.py down`（bootout 服务 + 杀 proxy，8188/8189/8190 释放；主进程/design 线不受影响，
   当时 0 running）。三个子命令全部失败，形态一致（`exit 1`）：
   `{"schema":"envelope/1","type":"envelope","ok":false,"command":"models",…,
     "error":{"code":"server_not_running",
       "message":"failed to fetch http://127.0.0.1:8188/models: <urlopen error [Errno 61] Connection refused>",
       "hint":"check `--where` and network connectivity","details":null}}`
   - `list-folder loras`：同码同 hint，URL 变为 `…/models/loras`；
   - `search --text test`：**hint 不同**（`"check connectivity / auth"`），message 前缀 `models search failed:`；
   - 对比源码（`command/models/search.py`）：HTTPError 分支才带 `details={status,body[:1000]}` 且 hint 是
     `run \`comfy launch\` to start a local server`——本次是连接级失败（URLError→OSError Errno 61），
     走的是无 details 的另一分支。即失败形态有两类：**连接拒绝（Errno 61，proxy 未起）** 与
     **HTTP 非 2xx（details 带 status/body）**，两者同码 `server_not_running` 但 message/hint/details 可区分。
3. 恢复 `python3 ctl.py start --no-app --once`：检测「plist 在但未加载」自动重新 bootstrap，
   pid 87497、三端口在听 → wan 上游；成功基线复验 `ok=True count=43`；`ctl.py doctor` 0 ERR。
   （比 §7 记的手工 bootstrap 干净：`do_start` 里就有这一分支，别再手工敲 launchctl。）
4. MCP 层行为（源码判读，未另起 MCP server 验证）：`_run_comfy` → `_unwrap_envelope` 对
   `ok:false` 的 envelope 抛 `ComfyCliError`，message 含 `[server_not_running]:` + hint，
   code 透传给 agent —— 即 proxy 未起时 agent 拿到的是**结构化失败**而非挂起/超时。

结论已回填 `LibTV-DESIGN.md` §9 表「通路 2」行（缺口清零）与 §11.9（剩余缺口清零）。

### 双链路自动回退：实现 → 当天回退为单一入口（2027-01-02，用户口径纠偏 × 2）

用户第一次纠正：`10.203.3.52` 与 `121.17.49.99` **只是同一批 ComfyUI 的两个 IP，业务上不区分**，只是物理链路不同；
之所以不想用 VPN，是因为 VPN 客户端断网不能自动重启。此前「wan 公网暴露 WARN」「切回局域网」「VPN 是前提」
的口径作废。据此实现了整套自动回退（`runtime/shim.py` / `proxy.py` / `design_proxy.py` / `ctl.py`）：
`read_profile_hosts()` 把 `upstream-profile.json` 拆成「偏好链路名 + 两条入口 host + 端口表」；
`resolve_cluster()` 逐端口在两条入口中挑 TCP 可达的 `(host, p)`，5 s `LINK_TTL` + `chosen` 滞回防抖，
显式改偏好时清滞回，全断回落偏好入口让上层照常报 unreachable；`_apply_upstream_config()` 只在非
sidecar / 非环境变量的生产形态打开 `AUTO_LINK`；proxy `--multi` 每建连按实例端口重解析；Design 反代只在
启动时解析，保护 01-02 Router 亲和；`expected_background()` 按可达性挑实例；新增 `ctl upstream sync-background`。
真跑验证：`127.0.0.1`/`::1` 模拟两条链路的逐端口回退与滞回通过（macOS 上 `127.0.0.2` 绑不上，报 Errno 49，勿再试）；
全量 10 个测试 + 门禁全绿。**当天两条链路的可达性就互换过一次**（上午只有公网口通，下午只有局域网口通），机制有效。

**当天随后回退为单一入口**，触发链是挖矿入侵的完整闭环：
- 8001 `/history` 里 6 条成功任务是 `StringFormat`（ComfyUI 0.49.3 核心 `comfy_extras/nodes_string`）的
  f-string 沙箱逃逸：先探测 `ComfyUI\input` 路径，再 `ctypes.cdll` 加载 `input/nv_*.dll`；
  宿主机 `gpu-healthd/`（伪装 NVIDIA Telemetry 的 131 MB 挖矿体 + `nvidia_telemetry.py` + `nv_governor.py`）
  持久化在 HKCU Run + 启动目录 VBS，矿池 `stratum+ssl://cdn.23.137.248.224.sslip.io:443`，C2 `23.137.248.211`，
  按 GPU 空闲动态启停（`status.json` 的 `suspended:true` 用来避开真实生成任务）；`input` 下累计投放 188+ 个 `nv_*.dll`。
- 已清理：杀进程、删持久化与 `gpu-healthd`、清空全部 `nv_*.dll`、防火墙出站封 C2、8000 的 `comfyui-notebook`
  （`NotebookCell` = 任意 Python 执行）停用；`PreviewAny`/`StringFormat` 是**核心节点**，停自定义节点堵不住这条链，
  真正的修复是关掉公网暴露。
- 用户随后在路由器侧**永久关闭** `121.17.49.99` 的端口转发，并要求「切换的功能取消」。公网口既已关闭，
  双入口机制失去存在意义（YAGNI），且实例重启后 4 分钟就被再次投递载荷（`nv_339375.dll` 17:41、`nv_2fefb9.dll`
  17:49，均经 8001 `/prompt`）说明暴露面必须收敛而不是靠选路绕行。
- 拆除实现：shim 回到 `UPSTREAM_HOST` 单地址 × `DEFAULT_PORTS`（sidecar > env > 内置集群；`pinned` 分支补上
  从 env 显式取 host/port —— 旧代码只在 import 时读 env，测试在 import 后设 env 会拿到旧值）；proxy `--multi`
  与 design_proxy 回到静态上游（design 保留 `LINK_HOSTS` argv 重写，防止内置 agent 去探已关闭链路）；
  `ctl upstream` 只剩 `status`/`sync-background`，TUI 删 `u` 热键，`upstream-profile.json`/`upstream_switch`/
  `resolve_cluster`/`AUTO_LINK`/`LINK_TTL` 全部移除。`tests/test_upstream_profile.py` 重写为单入口语义 8 项；
  `test_guardian.py` 默认上游改为 `shim.upstream_cluster()[0]`（钉死偏好链路会在公网口关闭后 502）。
- 防火墙白名单实测教训：把 ComfyUI 入站规则收紧到 `checkip` 给出的出口 IP + `10.202.5.0/24` 后**三条线全断**
  （公网口经路由器 NAT，真实源与 `checkip` 出口不一定一致；Comfy Desktop 停实例时会连它的入站规则一起删）。
  结论：公网暴露的收敛在路由器/防火墙侧一次性做掉，别在运行体上做动态白名单。
- 收尾验证：全量 10 个测试文件 + `ctl.py build` + 两个 `install-service --force` + `doctor` 全绿
  （远端 `10.203.3.52:8000/8001/8002` 三实例 0.49.3 健康，GPU 0%，无挖矿进程/持久化/`nv_*.dll` 残留）。
