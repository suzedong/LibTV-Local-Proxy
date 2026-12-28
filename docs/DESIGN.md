# LibTV Local Proxy 设计文档

> 日期：2026-12-28 · 状态：已实现链路的 as-built 规格 + 下一阶段演进设计
> 前置阅读：`RESEARCH.md`（调研与逆向过程记录，本文不重复推导过程，只给结论、契约和取舍）
> 适用版本：LibTV 1.1.21（`com.liblib.libtvdesktop`）/ 远端 ComfyUI 0.49.3 × 3（10.203.3.52:8000-8002）

---

## 0. 文档定位

| 章节性质 | 标记 | 含义 |
| --- | --- | --- |
| 已验证 | ✅ | 真 app 或 `test_guardian.py` 实测通过，可直接照此复现 |
| 已实现未压测 | ⚠️ | 代码在链路里，但只在单实例/串行场景下跑过 |
| 设计待定 | 🔶 | 本文给出的目标设计，尚未实现，实现前需复核契约影响 |

**通路模型（12-28 定稿，与 `RESEARCH.md` 一致）**：整个方案只有两条接入通路 ——
① 本机 H3 托管（asar 补丁 + `shim.py` 反代）；② comfy-mcp 插件把远端当本机（comfy-cli `background` 键 + `proxy.py`）。
生成模式已实测 **t2v / i2v / r2v / flf2v 四路全绿**（`RESEARCH.md` §4.7），本文 §4、§11.3 已按此更新。

---

## 1. 目标与非目标

### 1.1 目标

1. ✅ 让 LibTV **画布上的「本机 H3」入口**（t2v / i2v / r2v / flf2v，均已实测；full 档见 §11.10）在 macOS 上可用，
   实际推理落到局域网三张 RTX 4090，**不消耗云端积分**。
2. 不修改 LibTV 生成的 workflow（图不改、节点不改、产物名不改），只在**运行时环境层**做替换：
   「LibTV 以为本机有个私有 ComfyUI fork，实际是反代到远端集群」。
3. 产物回流到画布节点与项目资源目录，路径、命名、凭证链完全满足 LibTV 原生校验，
   使其无法（也无需）区分本地图与代理图。
4. 整套改造可**脚本化重建**：LibTV 升级后能在一条流水线内完成 extract → patch → repack → 重部署 → 协议回归。
5. ✅ 通路 2 同样把远端当本机：agent 经 comfy-mcp 的 35 个工具（提交 / 槽位 / 模板 / 作业 / 模型）操作远端集群，
   其中 `models` 族硬依赖 `proxy.py`（§2.1）。

### 1.2 非目标

| 不做 | 原因 |
| --- | --- |
| 把远端集群的非 H3 链路（图像 11 / 音频 2 / 工具 1 条等）搬进画布选择器 | 需要向 LibTV 注册自定义节点与模型目录，成本远高于收益；这些能力已由**通路 2**（comfy-mcp `run_workflow` + 模板库 + 槽位）覆盖，产物落项目 `comfy_out/`，进画布时再 `place_local_asset` |
| 顶替 LibTV 云端 API（tts、人声分离、云端擦除等积分类） | 完全不同的接入面（LibTV 自有云 API），与 H3 托管环境无关；另立线 |
| 顶替素材理解 / 剪辑合成 / 画布编排 / 导演台 | 既定策略：只顶替【生成】类入口 |
| 让「假 ComfyUI」通过 UI 的**本机模型开关**而不打补丁 | 已证伪：平台闸 + GPU 闸硬编码在 JS 里，无环境变量后门（`RESEARCH.md` §4.6 方案 A ❌） |
| 双机高可用 / 多用户 | 单机单人场景 |

### 1.3 验收判据（可自动判定）

- `test_guardian.py` 全绿（协议层回归基线）。
- 模型管理页托管环境开关 → 日志依次出现 `startRequested → spawned → ready`。
- 画布「本地 H3」生成 → `phase:"succeeded"` + `delivery:"delivered"` +
  `h3-runtime-memory-released {phase:"succeeded"}`；无 `h3-observation-failed`。
- 受管目录内出现 `outputs/<outputNamespace>/video_00001_.mp4`（0600、nlink=1、目录内唯一文件）。
- 项目资源目录出现成片副本，画布节点显示该资产。

---

## 2. 总体架构

### 2.1 两条通路（只有两条）

**通路 1 — 本机 H3 托管（LibTV 原生生成入口被接管）**

```
LibTV 主进程（asar 11 处补丁，G1..G7 已放行）
  → spawn "python_embeded/python.exe"（= shebang + shim.py）
      │ bootstrap 56B / report fd3 / 签名 HTTP+WS（X-LibTV-H3-*）
      ▼
  shim.py  ← 伪装 LibTV 私有 ComfyUI fork，绑 127.0.0.1:<随机端口>
      · attestation / challenge / system_stats 改写
      · graph 原样转发（不改）
      · /upload/image 与 /history 归一化 + 产物回写
      │ 剥 X-LibTV-H3-* 签名头
      ▼
  远端集群 10.203.3.52:8000 / 8001 / 8002（标准 ComfyUI 0.49.3）
```

**通路 2 — comfy-mcp 把远端当本机（agent 侧提交）**

```
canda agent → mcp__public_comfyui_comfy_local__*（comfy-mcp v0.2.0，35 个工具，
              每个都是 _run_comfy(...) 包一层 comfy CLI，自身不实现 HTTP）
  → comfy-cli 1.12.0 解析 "local" 目标，两条不同路径：
      ① run/jobs/workflow/templates 族 → 读 config.ini 的 background 键
         background = (10.203.3.52, 8000, 1)  → 直连远端（本机无需任何 ComfyUI）
      ② models 族 → resolve_target() 不读 background，硬编码回落 127.0.0.1:8188
         → 必须有 proxy.py 转发
      ▼
  同一批远端实例（与通路 1 共用卡与权重池）
```

- **通路 1 是产品主线**：走 LibTV 原生「本地 H3」入口，用户无感知，产物自动回画布与项目资源目录。
- **通路 2 是 agent 主线**：`run_workflow`(=`comfy run --workflow`，吃 API 或 UI-export) →
  `watch_job`/`job_status` → `fetch_outputs`，配 `list_workflow_slots`/`set_workflow_slot`/`vary_workflow`
  与 `search_templates`/`get_template`/`fetch_template`（内置 558 条官方模板）。
  实测台账：3 条 job 记录 `where:"local"` `host:"10.203.3.52"` 全 `completed`（`RESEARCH.md` §2）。
  产物落点是**项目 `comfy_out/<jobId>_NNN.<ext>`**，与通路 1 的 `resources/` 不是同一处（两条线的产物目录不同）。
- **`proxy.py` 不是兜底，是通路 2 的必经件**：`models` 族硬编码 8188；实测 `search_models`
  是最高频 comfy 工具（6 次调用）。`--multi` 映射 8188/8189/8190 → 8000/8001/8002，纯 TCP，HTTP+WS 通吃。
- 两条通路互不依赖（shim 停 → 画布本机 H3 不可用；`proxy.py` 停 → 只影响 models 族），
  但**共用同一批 4090 与权重池** → 并发时互相抢卡，统一选路见 §11.1。

### 2.2 分层职责

| 层 | 载体 | 负责 | 明确不负责 |
| --- | --- | --- | --- |
| 门禁层 | `patch_asar.py`（11 处补丁） | 放行 darwin/arm64、跳过安装态与 GPU 探测、去掉 `model_paths_sha256` 比对、旁路磁盘空间闸 | 不改协议、不改 graph、不改 UI 文案与模型选择器 |
| 运行时替身层 | `shim.py`（部署为 `python_embeded/python.exe`） | Guardian 协议应答、反代、`/system_stats` 改写、history 归一化、产物回写 | 不选路（单上游）、不排队、不并发回写压测 |
| 数据层 | `local-h3/` 受管目录 | 供主进程校验的目录树与状态文件 | 不放真权重（权重在远端共享池） |
| 集群层 | 远端 3 实例 + 共享模型池 | 真推理 | 不知道自己是替身，无验签 |
| 插件层（通路 2） | comfyui@public = comfy-mcp v0.2.0 + Canda `select_workspace` 补丁 | 把 35 个工具包成 comfy CLI，经 `background` 键远程化 | 不读任何地址环境变量（也不需要）、不改 LibTV、不参与通路 1 |
| 转发层（通路 2） | `proxy.py` | 本机 8188/8189/8190 → 远端 8000/8001/8002，供 `models` 族 | 不参与 `run`/`jobs` 族（那走 background 键） |

### 2.3 磁盘布局（实测）

```
~/Library/Application Support/LibTV/local-h3/
├── .h3-root.json                    # {schemaVersion:1, releaseId, claimedAt, installationId, root}
├── runtime/h3-managed-v1-20260928/
│   ├── ComfyUI/main.py              # 占位（Fe() 已被补丁旁路，仅为语义自洽）
│   └── python_embeded/python.exe    # ★ shim.py + "#!/usr/bin/python3" shebang（非真二进制）
├── models/{diffusion_models,text_encoders,vae,loras}/   # 空目录 + .comfy-defaults
├── state/
│   ├── tasks/<attemptId>.json        # schemaVersion:3，attempt 全生命周期
│   ├── runtime-<uuid>/model-paths.json   # libtv_h3 → 四类模型目录（远端路径无关）
│   ├── generation-inputs/input-*.blob    # 图生视频输入原件（6.8 MB PNG 实测）
│   └── generation-input-ledger.json      # handle → blob/attempt/consumedBy(operationId,runtimeGeneration)
├── work/{input,user}/  outputs/<outputNamespace>/video_00001_.mp4
├── downloads/  staging/  recovery/  pending-delete/
└── shim-upstream.json                # 🔶 sidecar 指定上游（当前不存在 → 回落默认 10.203.3.52:8000）
```

关键：**shim 不能靠环境变量拿上游地址**——主进程 spawn 时会清洗环境，只能读 sidecar。

### 2.4 载荷来源（通路 2）与远端事实判据

workflow JSON 两源：

| 源 | 内容 | 状态 |
| --- | --- | --- |
| ① 画布导出的 UI 工作流 | 自带 `definitions` 子图定义（5 节点 + UUID 自定义节点 + `SaveImage`/`ResolutionSelector`），`comfy run` 直接吃 UI-export | ✅ 已实测出片（`minimax_h3_image_t2i_0021{6,7,8}_.png`） |
| ② comfy-cli 内置模板库 | `search_templates` / `get_template` / `fetch_template`（≈558 行官方模板，含 `comfy workflow slots` 槽位机制） | ✅ 已实测调用 |

画布选择器里没有的远端能力（图像族编辑/外扩/抠图、音乐与音效、抽帧、视频续接、controlnet）只能经通路 2 提交。
**长期判据**：远端 `/object_info` 里有节点 ≠ 能跑，必须先确认权重实装
（`search_models`/`check_models` 经 8188，或直接读 loader 的可选文件名），再提交。

---

## 3. 契约（不可违反的部分）

这一节是整套方案的承重墙。任一条被破坏，任务会卡在 running 直到超时。

### 3.1 bootstrap（父 → 子，stdin）✅

`"H3B1"` + u32BE `generation` + 16B `instance` + 32B `secret` = **56 字节**。
`secret` 每次 spawn 现生成（`crypto.randomBytes`），`generation` 单调递增。

### 3.2 attestation（子 → 父，**fd 3**，不是 stdout）✅

```
[u32BE len = len(payload) + 32][payload JSON][32B HMAC]
HMAC = sha256(secret, "libtv:h3:report-v1\0" || payload)
```

- 传输控制通道是 `stdio[3]`（spawn 4 个 pipe，父读 `f.stdio[3]`）；stdout/stderr 只进 managedLogs。
- `close(3)` 产生的 EOF 触发父进程 `finishReport()`，**不 close 会卡住**。
- `len` 前缀覆盖 **payload+HMAC**（`hf()` 要求 `e.length === 4 + r`）。
- payload 键序必须等于 `uf` 排序：`fork_id, generation, instance, model_paths_sha256, nodes, port, upstream_version, version`；
  序列化必须是紧凑 JSON 且与 `ff()` 重序列化**逐字节相等**（`ensure_ascii=True` 等价）。
- `nodes` 必须按 UTF-8 字节严格升序（`pf()`），且 ⊇ 29 个 `requiredNodes`
  （含 `MiniMaxH3ImageToVideo` / `MiniMaxH3ReferenceToVideo` / `ComfySwitchNode` / `ResolutionSelector` / `VAEDecodeAudio`）。
  实测做法：直接取远端 `/object_info` 的 1403 个节点名排序。
- `model_paths_sha256` 填 `"0"×64`，靠补丁 #8 取消比对；`fork_id="comfy-v0.36.0-libtv-h3-v1"`、`upstream_version="0.36.0"`。
- 代价：拉 `/object_info` 是 spawn→ready 的主要耗时（实测 25.7 s）→ 见 §11.6 缓存化。

### 3.3 challenge 与连接绑定 ✅

```
GET /.libtv/h3/challenge  +  X-LibTV-H3-Challenge-Nonce: <16B hex>
→ 200，body 必须为空，凭证在响应头：
  X-LibTV-H3-{Version:"1", Generation, Instance, Proof}
Proof = HMAC(secret, "libtv:h3:conn-v1\0" || u32BE(gen) || instance || nonce)
```

- `nf()` 校验 `body.length === 0`，从 `rawHeaders` 读凭证（响应体里给 = 失败）。
- 后续签名请求被**钉在同一 keep-alive socket** 上 → shim 必须保持 HTTP/1.1 keep-alive 且正确回 `Content-Length`。

### 3.4 每请求签名（shim 只需剥离，不需校验）✅

主进程每个 HTTP/WS 请求带 `X-LibTV-H3-{Version,Generation,Timestamp,Nonce,Mac}`；
`Mac = HMAC(secret, "libtv:h3:req-v1\0" || gen || instance || u64BE(ts) || nonce || u16(mLen) || method || u16(pLen) || path || wsFlag)`。
**响应不验签** → shim 无需签名能力；转发前必须把这 6 个签名头剥掉（远端不认，且会污染缓存键）。

### 3.5 健康校验 `qu()`（`GET /system_stats`）✅

必须满足：`system.os=="win32"`、`embedded_python==true`、`pytorch_version=="2.13.0+cu130"`、
`devices[0].type=="cuda"` 且 `name` 非空、`vram_total>0`。
shim 策略：取远端真实响应，**只改写这四处字段**，其余透传（保留真实 VRAM/显存名，便于观察）。

### 3.6 history 严格契约 `is(e,t)` ✅（本轮唯一卡点，必须永久守住）

| 校验点 | 要求 | 远端 0.49.3 原生行为 |
| --- | --- | --- |
| 顶层 | `Object.keys(history)` **恰好** `[promptId]`；空对象 ⇒ `pending` | 按 `/history/<id>` 请求时满足 |
| status | `status_str=="success" && completed===true`；`error + completed:false` ⇒ interrupted/failed | 一致 |
| prompt | `prompt[1]===promptId` 且 `Ar(prompt[2])===graphDigest` | 一致（graph 未改写 ⇒ digest 必然一致） |
| outputs 键 | ⊆ `{"92"}` ∪ {graph 中 `class_type=="LoadVideo"` 的节点}，且**必须含 92** | 一致（`ns()`：`LoadVideo`/`GetVideoComponents` 会在 history 里产生额外输出项，故被放行） |
| 产物项键 | `outputs[92].images.length===1`，键集 **恰好** `{filename, subfolder, type}` | ❌ 多带 `id`/`metadata` ⇒ 每次轮询 `be()` |
| 文件名 | `/^video_[0-9]{5,}_.mp4$/u`、`subfolder===record.outputNamespace`、`type==="output"` | 由 graph 的 `filename_prefix="<ns>/video"` 决定，天然满足 |

⇒ shim 的 `_normalize_history()` 在返回前把产物项裁成恰好三键。**这是与上游版本耦合最深的假设**，
远端 ComfyUI 升级时必须重新核验（§11.5）。

失败表现：`h3-observation-failed {failures:N}` 每 ~32 s 递增，任务永远 running。

### 3.7 产物落盘不变量（`ic()`）✅

主进程只认受管目录里的**本地普通文件**：

1. 回写必须发生在 **返回 `/history` 之前**（先落盘再让主进程读到 completed）。
2. 临时文件必须建在 `outputs` **之外**（`local-h3/`），再 `os.replace` 进命名空间目录
   ——否则 readdir 会看到多于 1 个文件，`ic()` 失败。
3. 权限 0600、`nlink==1`、命名空间目录内**恰好 1 个文件**。
4. 完成凭证绑定文件名不可改写：
   `Ar(["h3-authenticated-history-v1", operationId, outputNamespace, runtimeGeneration, promptId, graphDigest, fileName])`。

### 3.8 输入上传（i2v / r2v / flf2v）✅

`/upload/image` 是长连接隧道里**唯一**可带 body 的写接口——`nf()` 白名单只放
`GET /prompt|/history|/view|/object_info|/system_stats` + `POST /upload/image`。

主进程把 `state/generation-inputs/input-*.blob` 推给运行时，graph 里以
`LoadImage{image:"h3-<uuidv4>.<ext>"}`（或 `LoadVideo` / `LoadAudio`）引用；
ledger 用 handle→blob→`consumedBy{operationId,runtimeGeneration}` 记账。

| 校验点 | 要求 | 远端 0.49.3 原生行为 |
| --- | --- | --- |
| 请求文件名 | `h3-<uuidv4>.<ext>`，扩展名由 content-type 反推（png/jpg/jpeg/webp/mp4/mov/webm/m4a/mp3/wav） | 由 shim 侧决定，满足 |
| 请求 body | multipart 原样转发；`content-type` 需匹配 `tf` 正则。**请求体没有 64 KiB 限制**（早前结论已更正） | 满足 |
| 响应顶层键 | **恰好** `name` / `subfolder` / `type`，可再带 `asset` | 满足 |
| 响应值 | `name` 等于发出的文件名、`subfolder===""`、`type==="input"` | 满足 |
| `asset` 键集 | 若给出则**恰好** `id`/`name`/`asset_hash`/`size`/`mime_type`/`tags` | ❌ 多带 `preview_url` ⇒ 提交即失败 |

⇒ shim 的 `_normalize_upload()`：裁顶层键；`asset` 不完整时**整个丢弃**（可选字段，宁缺毋滥）。
失败表现特殊——**提交即失败、不产生 running 任务**（区别于 §3.6 的 `observation-failed` 递增）。
取证：`/tmp/h3_probe/upload_raw.json`（上游原始，含 `preview_url`）vs `upload.json`（归一化后 6 键 asset）。

远端约束：`/upload/image` 不接受 `overwrite=true`。

素材上限 `LOCAL_H3_INPUT_LIMITS`（`rt`）与槽位上限 `Kt={images:9, videos:3, audios:3}`：

```
image  maxCount 9,  maxBytes 16 MiB   (png / jpeg / webp)
video  maxCount 3,  maxBytes 50 MiB   (mp4 / quicktime / webm)
audio  maxCount 3,  maxBytes 15 MiB   (mpeg / wav / mp4 / aac / flac)
maxTotalCount 12 · minClipSec 2 · maxClipSec 15 · maxTotalSecPerKind 15
```

两个 64 KiB 常量各是各的，别混：`Br`=prompt 优化请求 body 上限、`Yt`=上传**响应**读取上限（JSON 很小）。

### 3.9 模型名对齐不变量 ✅（已固化为事实，仍需自检）

LibTV 编译出的 graph 直接写死权重文件名；权重清单在 `model-license-consent-store-*.js` 里是硬编码 artifact 组：

| artifact 组 | 文件 | 用于 |
| --- | --- | --- |
| `h3-lite-frame-model`（20,970,379,616 B） | `minimax_h3_fl2va_pruned_int8_convrot.safetensors` | **t2v / i2v / flf2v 共用同一个 frame 权重**（不存在 t2v 专用 UNET） |
| `h3-lite-reference-model` | `minimax_h3_ref2va_pruned_int8_convrot.safetensors` | r2v |
| `h3-lite-text-encoder` | `qwen3vl_32b_minimax_h3_nvfp4_awq.safetensors`（`type=minimax`） | 全部 |
| `h3-common-vaes` | `minimax_h3_video_vae_fp16.safetensors` / `minimax_h3_audio_vae_fp32.safetensors` | 全部 |
| turbo LoRA | `minimax_h3_fl2v_turbo_8step_v1.0_comfyui_bf16`（t2v=i2v=flf2v） / `minimax_h3_ref2v_turbo_4step_v0.1_comfyui_bf16`（r2v） | Turbo 开 |

⇒ **远端共享模型池必须存在同名文件**：`10.203.3.52:8000/object_info` 已确认上表 4 个文件全部实装
（UNETLoader 14 项、LoraLoaderModelOnly 11 项可见）。
换档位（full）或换 Turbo 前，先按 graph 里的文件名清单去远端池核对；缺文件的表现是 `generation-failed`。
另外远端必须有 `LoadVideo(file)` / `LoadAudio(audio)` / `GetVideoComponents(video)` 三个节点（已确认存在），
否则 r2v 的混合参考图无法编译。

---

## 4. 端到端时序（✅ 已验证链路）

```
主进程 spawn python_embeded/python.exe（generation++，环境被清洗）
 → shim 读 stdin 56B bootstrap
 → 拉远端 /object_info（1403 节点）→ 127.0.0.1:0 起 HTTP/WS 反代
 → fd3 写 attestation + close(3)            → 父 finishReport() → spawned
 → GET /.libtv/h3/challenge（空 body + 头凭证，钉 socket）
 → 签名 GET /system_stats（rewrite 过 qu）  → ready
 → POST /upload/image ×N（t2v 0 / i2v 1 / flf2v 2 / r2v ≥1，可含 video·audio）→ 远端 input 目录
 → POST /prompt {"prompt":<graph>, "prompt_id", "client_id"} → 远端（真 4090，140–170 s）
 → /ws 隧道透传进度（h3.generation-progress "first-progress" → "listener-ended"）
 → 轮询签名 GET /history/<promptId>
     shim: 远端产物 → /view?type=output → 原子落盘 outputs/<ns>/video_00001_.mp4
           → _normalize_history（裁三键）→ 返回 completed
 → is() 判定 completed → h3-runtime-memory-released{phase:"succeeded"}
 → delivery：复制到 LibTV Data/cache/.../projects/<pid>/resources/本地 H3 视频.mp4
 → background-task-changed status:"succeeded" phase:"delivered"
```

实测台账（四种 capability 全绿；细节见 `RESEARCH.md` §4.7）：

| generation / attempt | capability | 主节点 | 结果 | 产物 |
| --- | --- | --- | --- | --- |
| 5 | t2v | `MiniMaxH3ImageToVideo`（不填帧） | succeeded / delivered | 3,139,425 B |
| 6 | i2v | `MiniMaxH3ImageToVideo` + `first_frame=["114",0]` | succeeded / delivered | 2,754,888 B → `resources/视频.mp4`，sha256 `a0647561…fa461`（736×1312 / 24fps / 5.17 s） |
| 7 | r2v | `MiniMaxH3ReferenceToVideo` + `ref_images.ref_image_0/1` ← `LoadImage` 137/139 | succeeded / delivered | 3,575,590 B → `resources/视频_1.mp4`，sha256 `74e2729f…f66ee`（124 帧 / 5.167 s），`observation-failed` 0 |
| 8 | flf2v | `MiniMaxH3ImageToVideo` + `first_frame=["114",0]` + `last_frame=["127",0]` | succeeded / delivered | 3,105,565 B → `resources/视频_2.mp4`，sha256 `45cf533f…c2eef0` |

早期 4 个 attempt（ordinal 1 failed `generation-failed`、2/3/4 interrupted 因任务中被 `pkill`）保留作失败样本。

capability 由**画布 Agent 自行判定**，不由 LibTV 决定：1 张图必然路由到 i2v；
2 张图会在 r2v / flf2v 之间自选 → 要跑 flf2v 必须在指令里显式写「模式=首尾帧，capability 传 flf2v，
第一帧=X、最后一帧=Y（按此顺序）」，要跑 r2v 则写「模式=参考生视频 / capability 传 r2v」并给 ≥2 张参考图。
数量约束：`r2v → images>=1`；其余 `videos+audios===0 && images===(t2v?0 : i2v?1 : 2)`。
flf2v 语义已用 PSNR 定量验证：输出末帧 vs 尾帧输入 **28.73 dB**（几乎逐像素一致），
输出首帧 vs 第一帧输入 11.90 dB（横→竖重构图所致），对照对（错配方向）仅 8.5–8.6 dB → 接线方向正确。

---

## 5. 关键决策记录（含否决理由）

### D1 走「托管环境劫持」而不是「假 ComfyUI 骗过 UI」

`RESEARCH.md` §4.6 已扫遍 `process.env.*`，**没有 h3/debug 后门**；
G1 平台闸 `function ea(e){return e==="win32"}` 与 G3 GPU 闸在 JS 里硬编码，
UI 文案「本机 H3 只在 Windows 桌面端提供，**启动 ComfyUI 也没用**」正是 Guardian 协议（G5）的产品化表述。
⇒ 纯网络层伪装（方案 A）不成立，必须 asar 补丁 + shim 两层配合。**否决 A。**

### D2 补丁打 main process 的 asar，不打 renderer

协议校验、门禁、delivery 全在 `app.asar/main/local-h3-startup-dependencies-*.js`；
renderer 只做展示与 IPC schema（`$s`/`Gs`）。打 renderer 既改不到承重逻辑又增加 Electron 完整性风险。
实测 11 处 main 侧补丁后，renderer 无需任何改动 ⇒ **renderer 校验风险已排除（真 app 跑通）**。

### D3 补丁用「函数文本锚点 + count==1 断言」，不用字节偏移

minified 产物里偏移随任何改动漂移；文本锚点（如 `function ea(e){return e==="win32"}`）
在版本不变时唯一，且 `count!=1` 立即 abort，**把「静默失配」变成显式失败**。
代价：LibTV 升级后锚点大概率失配 → 这是**特性**（§11.7：宁可失败也不要跑半套补丁）。

### D4 shim 用 Python 脚本冒充 `python.exe`，不用真二进制/Node

Mac 上 exec 只看 shebang 与可执行位，文件名无关；LibTV spawn 的就是
`python_embeded/python.exe`，因此一条 `printf '#!/usr/bin/python3\n' + shim.py` 即完成「换引擎」。
Python 标准库足够（HTTP/WS 隧道/HMAC/struct），零依赖 → 无需 pip、无需打包，部署即改一个文件。
**否决 Node**：LibTV 自带 node 在 app 内，路径不稳；**否决编译二进制**：迭代成本高于收益。

### D5 图不改写，只改环境

graph 的 `filename_prefix="<outputNamespace>/video"` 已经是命名空间化的，
`Ar(prompt[2])===graphDigest` 与完成凭证都锚定原图。
⇒ 只要不碰 graph，digest 与凭证链自动成立。**任何「智能改图」（换采样器、换模型、注入 LoRA）都必须重算 digest**，
那是另一条风险线，当前明确不做（见 D9）。

### D6 上游地址走 sidecar `shim-upstream.json`，不用环境变量

spawn 清洗环境是 LibTV 行为，不可绕。sidecar 优先级高于 env（env 只用于测试注入）。

### D7 安装态先打补丁恒 `ready`，暂不伪造 `runtime.json`

`Fe()`/`Me()` 直接返回 ready 是**最小可跑面**，10 分钟就能把注意力放到协议上。
伪造 `runtime.json` 会让补丁面收缩、状态自洽，但属于 §11.4 演进项，不是打通链路的前置条件。
当前遗留：模型管理页/能力显示依赖安装清单，若出现「尚未部署」文案，才必须做 §11.4。

### D8 `/system_stats` 改写而非完全 mock

透传真实 devices、只覆盖 `qu()` 检查的四项，
既过闸又保留真实 VRAM/实例信息，便于后续 §11.1 选路时直接复用。

### D9 产物回写放在响应 `/history` 之前，且幂等靠本地文件存在性

LibTV 读到 completed 就会去受管目录取文件，回写晚一步即 404。
`BACKFILLED` 集合去重 + `os.path.isfile(target)` 跳过，使重启后（新 generation、内存清空）不会重复拉大文件。

### D10 通路 2 保持独立（`proxy.py` 不并入 shim）

comfy-cli 的 `models` 族硬编码 `127.0.0.1:8188`，与托管环境的随机端口不可统一；
纯 TCP 转发器（HTTP+WS 通吃）零协议耦合，作为独立进程更稳。**否决合并。**

### D11 提交层不自研，直接用 comfy-mcp 的 35 个工具

一套自研提交器要做的事（提交 / 轮询 / 取产物 / 占位符 / 种子 / 校验）在 comfy-mcp 里逐项有等价物，
且这些工具是 LibTV 官方插件自带的（`search_models`×6、`run_workflow`×3、`watch_job`×3、`fetch_outputs`×3 已在用）：

| 手工实现 | MCP 等价物 |
| --- | --- |
| 提交 graph | `run_workflow`（=`comfy run --workflow`，吃 API 或 UI-export，带进度推送） |
| 轮询与取消 | `watch_job` / `job_status` / `cancel_job` / `get_queue` |
| 取产物、取错因 | `fetch_outputs` / `get_execution_error` |
| 占位符与参数注入 | `list_workflow_slots` / `set_workflow_slot` / `vary_workflow`（`comfy workflow slots`） |
| 提交前校验 | `validate_workflow` |
| 链路来源 | `search_templates` / `get_template` / `fetch_template`（内置 ≈558 条） |
| 远端有什么节点 | `discover` / `search_nodes` / `get_node` / `nodes_*` |
| 权重 | `search_models` / `download_model` / `check_models`（走 8188 → `proxy.py`） |

**否决自研第二套提交器**：它与插件共用同一 comfy-cli 引擎，重复实现只会与插件漂移，而 LibTV 升级插件时自研层不会同步。
**代价**：只有两件事没有直接等价物——seed 随机化（用 `vary_workflow` 近似）
与自研的 `workflow_sha256` 台账（comfy 侧只有 `validate_workflow`，不落哈希）。
产物落点反而是现成的：`fetch_outputs` 直接写项目 `comfy_out/<jobId>_NNN.<ext>`（实测 3 个 PNG），
要把文件进画布时间线再补一次 `place_local_asset`。

---

## 6. 补丁层（门禁映射表）

`patch_asar.py` 作用于解包后的 `main/`，每条断言 `count==1`：

| # | 门禁 | 函数 | 补丁效果 |
| --- | --- | --- | --- |
| 1 | G1 平台 | `ea`（`isLocalH3SupportedHost`） | 放行 `darwin` |
| 2 | G3 GPU | `li` | accelerator throw 清空（noop） |
| 3 | G2 存储根 | `Na` | darwin 不再返回 `unsupported-platform` |
| 4 | G2 路径 | `Hc` | darwin 下用 `~/Library/Application Support/LibTV/local-h3` |
| 5 | G4 runtime | `Fe` | 直接 `ready`（附 `installedAt/archiveSha256/expandedBytes`） |
| 6 | G4 模型组 | `Me` | 直接 `ready`（`missing=[]`、`corrupted=[]`） |
| 7 | G5 spawn 前置 | `Dt`/`fd` 调用点 | runtime.json 与 VC-worker 检查旁路（`c=null`） |
| 8 | Guardian | `hf` | 去掉 `model_paths_sha256` 与安装清单比对 |
| 9 | preflight | 磁盘空间闸 | 短路（`if(!1)`） |
| 10 | G6 verify-installation | `Yn` | 平台闸扩到 `win32||darwin`、arch 扩到 `x64||arm64` |
| 11 | G7 verifyAccelerator | `hostProbe` 调用点 | GPU kind 强制 true |

**补丁语义边界**：只放行门禁与安装态校验，**不触碰 Guardian 协议本身**（`hf` 只删一项比对，
framing/键序/HMAC 仍由 shim 真实满足）——这是为什么协议层测试（`test_guardian.py`）能在真 app 之前就把 90% 的问题挡掉。

**漂移判定（`verify_patch.py`，已实现）**：锚点从 `patch_asar.PATCHES` 直接 import，绝不两处定义。
逐锚点给出 `PATCHED / PATCHABLE / AMBIGUOUS / DRIFT / MISSING-FILE`，并同时扫描多个目标
（解包目录 `main/`、`/tmp/LibTV-P.app` 的运行副本、`/Applications/LibTV.app` 的厂商副本）。
两个 chunk 带内容哈希名 → 单列「chunk 名匹配」行：升级改名会先炸出 `MISSING-FILE` + `DRIFT(found=[新名])`，
此时只需更新 `patch_asar.py` 的 `CONSENT` / `LH3` 两个常量。另附运行时校验：受管 `python.exe`（去 shebang）
sha256 是否等于工作区 `shim.py`。`--record` 写 `patch-baseline.json`（版本 + asar sha256 + 逐锚点状态），
`--diff` 给出升级后的变化清单，`--apply` 在「全部 PATCHABLE」时重放补丁。实测：注入假形态 → `DRIFT`、
改名 → `MISSING-FILE`，退出码 1（防线本身可证伪）。

---

## 7. 失效模式与诊断

| 现象（日志/状态） | 根因 | 第一手证据 |
| --- | --- | --- |
| `h3-observation-failed {failures:N}` 每 ~32 s 递增，任务永 running | history 产物项键集不合法（`id`/`metadata`） | `/tmp/h3_probe/history.json` |
| `h3-task-runtime-crashed reason:"runtime-crashed"` | 任务 running 时 `pkill` 掉 shim（部署时机错） | `main.log` |
| `H3_INTERRUPTED` | 上游或本机被打断 | 同上 |
| `H3_TARGET_NOT_LOCAL_NODE` | 重试指向了非本地 H3 节点（agent 选错节点） | 同上 |
| 卡在 `spawned` 不进 `ready` | attestation framing/键序/nodes 升序不合法；或 `close(3)` 缺失 | shim 日志 `/tmp/h3_shim.log` |
| challenge 后立刻断连 | 响应带 body 或凭证放错位置（必须在 header） | `test_guardian.py` 步骤 3 |
| `generation-failed`（远端） | 远端缺同名权重 / 节点缺失 | `/tmp/h3_probe/prompt.json` 对照远端模型池 |
| 上传后**提交即失败**、无 running 任务 | `/upload/image` 响应顶层键或 `asset` 键集不合法（原生多带 `asset.preview_url`） | `/tmp/h3_probe/upload_raw.json` vs `upload.json` |
| 产物在受管目录但画布无资产 | `delivery` 未跑（nlink/权限/多文件破坏 `ic()`） | `ls -l@ outputs/<ns>/` |

取证点（当前默认开启，见 §11.8）：

```
/tmp/h3_shim.log            # shim stderr（含回写、ws 转发、bootstrap gen）
/tmp/h3_probe/prompt.json   # 实际提交的 graph（含模型文件名、filename_prefix、节点 id 前缀 105:/140:）
/tmp/h3_probe/history.json  # 归一化后的 history（注意每次轮询覆盖）
/tmp/h3_probe/upload.json   # 归一化后的上传响应；upload_raw.json = 上游原始（对照 asset）
~/Library/Application Support/LibTV/logs/main.log   # 结构化事件（seq/scope/data）
~/Library/Application Support/LibTV/local-h3/state/tasks/<attemptId>.json
```

---

## 8. 部署与回滚

### 8.1 asar 补丁（一条命令）

```
./patch/build.sh                  # extract → verify → patch → pack → verify → 测试，产物 build/app.asar.patched
./patch/build.sh --deploy         # 再把产物装进运行副本 /tmp/LibTV-P.app（重启 app 才生效）
./patch/build.sh --seed-bundle    # 运行副本被 /tmp 清理后，从 /Applications/LibTV.app 重新复制一份
python3 patch/verify_patch.py --record    # 升级后把新版本已知good 状态固化为基线
```

`build.sh` 每次**从零解包**（`rm -rf /tmp/libtv_asar`）再打补丁，所以不存在「半套补丁」或补丁叠加；
打包后立刻用 `verify_patch.py --asar` 复检，逐锚点必须全是 `PATCHED`；最后跑 4 个测试，任一失败即停。

流水线实测跑通（2026-12-28），并暴露两个只有跑一遍才会撞到的坑：

1. **`extract` 需要同名 `.unpacked` 兄弟**：LibTV 的 asar 把 `main/sentry-native-stacktrace.node`（108 KB）
   按 unpacked 约定放在 asar 外，`asar extract` 会去读 `app.asar.orig.unpacked/` → 缺符号链接就 `ENOENT` 中止。
2. **`pack` 必须带 `--unpack "**/*.node"`**：否则原生模块被塞进 asar 内（产物大 108 KB，且 `.node`
   不能从 asar 里 `dlopen`，sentry 起不来）。带该参数后产物 41,976,044 B（= 原版 + 21 B）。
3. **产物与运行副本仍有 329 B 差异**：`/tmp/LibTV-P.app` 的 `main/product-window-dependencies-Cp2XRkw1.js`
   里有临时探针 `console.log("[H3DBG] owner=undefined")` / `"[H3DBG] stage=..."`，**不属于 11 处门禁补丁**，
   是一次性调试插桩。`verify_patch.py` 只判锚点，发现不了这类改动——要判「运行副本 == 可复现产物」
   必须比 sha256 或 `diff -rq`（`verify_patch.py` 已把逐目标 sha256 写进基线，`--diff` 可看出来）。
   下次 `--deploy` 会把这段探针冲掉（需要就重新插）。

手工分步（等价）：

```
1) 原版备份：vendor/app.asar.orig（41,976,023 B，gitignore）
2) npx --yes @electron/asar extract vendor/app.asar.orig /tmp/libtv_asar
3) python3 patch/verify_patch.py --dir /tmp/libtv_asar/main --only dir   # 先判漂移
4) python3 patch/patch_asar.py            # 任一锚点 count!=1 立即 FAIL 退出
5) npx --yes @electron/asar pack /tmp/libtv_asar build/app.asar.patched
6) 运行副本必须放在 /private/tmp/LibTV-P.app
```

⚠️ **当前实况（2026-12-28 校验）**：补丁存在于运行副本 `/private/tmp/LibTV-P.app`（1.1.21-1300，asar 41,976,373 B）
与仓库产物 `build/app.asar.patched`（41,976,044 B）；`/Applications/LibTV.app` 里的 asar 仍是**未打补丁**的原版
（与 `vendor/app.asar.orig` 同大小，逐锚点 `PATCHABLE`）。从「应用程序」里启动 LibTV = 回到原版 →
托管环境起不来（`runtime-start-timeout`）。`/tmp` 里的副本也可能被系统清理 → `--seed-bundle` 重建。

⚠️ **仓库里不放 bundle**：原先的 `LibTV-patched/LibTV.app`（1.0 GB、且 app.asar 已被挪走 = 装不回去的残破副本）
已于 2026-12-28 删除。bundle 只在 `/tmp/LibTV-P.app` 存在；即便保留，macOS「App 管理」TCC 也会让工作区内
的 `cp`/`touch` 一律 `Operation not permitted`（与沙箱开关无关）——这就是必须用 `/tmp` 副本运行的原因。
补丁会破坏代码签名，Electron 实测仍能跑；自动更新可能覆盖（`app-update.yml`）→ §11.7。

### 8.2 每次改 shim

```
{ printf '#!/usr/bin/python3\n'; cat runtime/shim.py; } \
  > "$HOME/Library/Application Support/LibTV/local-h3/runtime/h3-managed-v1-20260928/python_embeded/python.exe"
pkill -f "python_embeded/python.exe"     # 触发 generation++ 重新 spawn
python3 patch/verify_patch.py | grep 受管  # 部署后自检：受管 python.exe == runtime/shim.py
```

⚠️ 严禁在任务 running 时 pkill（→ `H3_INTERRUPTED` / `runtime-crashed`）。

### 8.3 指定上游实例

```
cat > "$HOME/Library/Application Support/LibTV/local-h3/shim-upstream.json" <<'JSON'
{"host":"10.203.3.52","port":8001}
JSON
```

### 8.4 回滚

```
cp vendor/app.asar.orig /tmp/LibTV-P.app/Contents/Resources/app.asar
rm -rf "$HOME/Library/Application Support/LibTV/local-h3"   # 清掉伪造安装树
```

### 8.5 通路 2（comfy-mcp）

```
# ① run/jobs/workflow/templates 族：写 background 键（无需本机 ComfyUI）
#    …/canda/data/plugins/public/comfyui/home/Library/Application Support/comfy-cli/config.ini
background = (10.203.3.52, 8000, 1)      # pid=1(launchd) 恒存活 → 键不会被清除

# ② models 族：必须让 8188 有服务
python3 runtime/proxy.py --multi           # 8188/8189/8190 → 8000/8001/8002
```

⚠️ agent 侧禁用 `launch_comfyui`/`stop_comfyui`（会在 Mac 上试图操作本机 ComfyUI；已实测 `stop` 打到 pid=1 无害）。

### 8.6 统一入口 `ctl.py`：CLI 内核 + TUI 薄壳

两条通路同时用时，需要先把「谁负责什么」讲清楚，否则启动器会变成第二个要维护的运行时：

| 产物 | 生命周期 | 谁启动它 |
| --- | --- | --- |
| `patch/patch_asar.py` + `patch/build.sh` | 只在构建期存在，运行时不参与 | 人（或 `ctl build`） |
| `runtime/shim.py` | 随主程序生灭，端口随机、只在隧道内可达 | **LibTV 主进程**（作为约定的 `python_embeded/python.exe` spawn） |
| `runtime/proxy.py` | 需要常驻，唯一我方要长期持有的进程 | 人 → 以后 LaunchAgent |

补丁不是「打完就完」：自动更新会覆盖 asar，`/tmp` 里的补丁副本会被清理，所以补丁必须当作**可重放的配方**看待，
每次使用前用锚点判定 + sha256 校验，而不是假设它还在。

本轮只实现**只读**部分（改东西的子命令下一轮加）：

```
python3 ctl.py doctor [--json]    # 体检，有 ERR 时 exit 1：锚点存活、产物 vs 正在跑的副本、
                                  #   vendor 基线 vs 已安装原版、受管 shim vs 工作区、proxy 是否在听、
                                  #   comfy-cli background 键、远端 3 实例健康 + 显存、running 任务计数
python3 ctl.py status  [--json]   # 现场：/tmp 补丁副本及谁在跑、进程、本机端口、最近 attempt、
                                  #   最近 comfy job、日志体积
```

首次跑就抓到真问题（说明这层只读体检值得存在）：

- 补丁副本名会漂（`/tmp/LibTV-P.app` → 实测同时并存 `M`/`N`/`O`/`P` 四个，asar 都是 `…6c3182ae`），
  而当时在跑的是 `LibTV-N.app` → 体检与状态必须**动态发现副本**，不能硬编码路径
  （`ctl.py` 与 `verify_patch.py` 的 `ASAR_CANDIDATES` 都已改成 glob `/tmp` + `/private/tmp`）。
- 仓库产物 `build/app.asar.patched`（`…5efe0a67`）≠ 正在跑的副本（`…6c3182ae`），差在一次性 `[H3DBG]` 探针 → `--deploy` 才能拉平。
- `/Applications/LibTV.app` 逐锚点 `PATCHABLE`（未被自动更新污染，符合预期）。
- `proxy.py` 三个端口都没在听 → 通路 2 的 `models` 族此刻必然失败，通路 1 不受影响。
- 远端 8002 只剩 1.0/24.0 GB 显存 → 两条通路同时提交会在同一张 4090 上排队。

`doctor`/`status` 全部只读：不改文件、不重启进程、不碰远端。写操作的子命令（`build/up/launch/tail/down/rollback`、
`install-service`、`tui`）实现时必须焊死这几条规则：绝不从 `/Applications/LibTV.app` 启动；有 running 任务时
拒绝 pkill shim / 拒绝重部署；绝不手动 spawn shim；绝不碰 `launch_comfyui`/`stop_comfyui`；
产物 sha ≠ 运行副本 → 先提示再 `--deploy`。

---

## 9. 测试策略

| 层 | 现有 | 覆盖 | 缺口 |
| --- | --- | --- | --- |
| 协议 | `test_guardian.py` ✅ | bootstrap / attestation（framing、键序、升序、nodes⊇、HMAC） / challenge 空 body+头凭证 / keep-alive socket 钉定 / `qu()` 四闸 / `POST /prompt` 透传 / WS 101 | — |
| 契约 | `test_history_contract.py` ✅ 9 项 / `test_upload_contract.py` ✅ 9 项 / `test_backfill_invariants.py` ✅ 9 项 | §3.6 产物项恰好三键、`LoadVideo` 类节点同样裁键、合规响应字节不变、幂等、非 JSON 原样透传、真 `remote_history.json` fixture 复检、`outputs` 节点 id ⊆ `{92}∪LoadVideo`；§3.8 裁 `asset.preview_url`、未知顶层键丢弃、`asset` 残缺整体丢弃、真 `upload_raw.json` 复检；§3.7 0600 + nlink==1 + 命名空间目录唯一 + 临时文件不落 `outputs/` 内 + 已回写不重拉 + 404 不留半成品 | 无跨进程 e2e（用假上游 `ThreadingHTTPServer`，真远端升级只能靠 fixture 复检） |
| 门禁 | `verify_patch.py` ✅ + `build.sh` ✅ + `ctl.py doctor` ⚠️（只读体检） + 真 app 手工 | 11 处锚点 × 多目标漂移判定、chunk 改名、运行时 shim 漂移、基线 diff、一条命令重放并复检、补丁副本动态发现与「产物≠在跑的副本」判定、running 任务闸门 | 无真 app 冒烟（`main.log` 事件序列断言） |
| 生成 | 真 app 手工 ✅ | t2v / i2v / r2v / flf2v 各 ×1 succeeded + delivered（§4） | 无 full 档位、无 Turbo 关闭、无多 attempt 并行 |
| 通路 2 | 真 app 手工 ✅ | `run_workflow`→`watch_job`→`fetch_outputs` ×3 completed；`search_models` 经 8188 | 无脚本化；`models` 族缺席 `proxy.py` 时的失败形态未固化 |

**仍要补的测试**：
1. `test_multi_upstream_routing.py`：prompt→(instance) 绑定后，history/view/ws 必须回到同一实例（依赖 §11.1 实现）。
2. 真 app 冒烟脚本：解析 `main.log`，断言事件序列与失败码缺席。
3. 通路 2 冒烟：`proxy.py` 未起时 `check_models` 的失败形态固化。

已补齐的三项（§3.6/§3.7/§3.8 三条最脆契约）用 `/tmp/h3_probe/` 的真 fixture 复检；fixture 不存在时自动跳过合成用例仍全跑。

---

## 10. 安全与边界

- shim 只绑 `127.0.0.1`，随机端口；`X-LibTV-H3-*` 签名头在转发前剥离，不泄漏 secret 派生物到远端。
- secret 只在内存（`SESSION`），不落日志。
- ⚠️ `H3_DEBUG_DIR` 目前**默认开启**，会把每次提交的 prompt graph 与 history 全量写进 `/tmp/h3_probe`
  （含用户提示词，且 history 被每次轮询覆盖）。上线前应改为 sidecar 开关（§11.8）。
- 远端 ComfyUI 绑 `0.0.0.0` 且无鉴权，只应在受信任局域网内使用；跨网段需 SSH 隧道（`-L 8188:127.0.0.1:8000`）。
- 本方案仅用于本机个人工作流；不改动 LibTV 云端行为、不绕过积分体系之外的任何限制。

---

## 11. 演进设计（按优先级）

### 11.1 N1 多实例选路与实例亲和 🔶（当前最大短板）

**问题**：shim 只有单上游，三张卡只用一张；且 ComfyUI 的 `history`/`view`/`queue` 是**实例本地**的，
换实例后取不到产物。

**设计**：

1. sidecar 升级为集群形态：
   `{"upstreams":[{"host":"10.203.3.52","port":8000},…],"policy":"vram_free"|"fixed"}`
2. **亲和表**：`prompt_id → (host,port)` 与 `client_id → (host,port)`，持久化到
   `local-h3/shim-routes.json`（重启后仍可取产物）。
3. 选路时机：`POST /prompt` 前读各实例 `/queue`（`running+pending==0` 为空闲）与
   `/system_stats.devices[0].vram_free`（平铺字段），取最优；把 `client_id` 也绑定，
   使 `/ws?clientId=…` 回到同一实例（WS 升级时拿不到 prompt_id，只能靠 clientId）。
4. `GET /history/<id>`：命中亲和表直连；未命中（例如 shim 重启）则并发探测三实例，取首个含该 key 者并落表。
5. `GET /view`：按产物坐标在亲和实例上取；未知时按三实例轮询。
6. `/system_stats`：`qu()` 只看 `devices[0]`，可聚合报告（保持 `vram_total>0`）；
   `/queue` 若要给 UI 看则做聚合视图——**当前主进程不读 `/queue`，优先级低**。

**契约影响**：无（graph 与 digest 不变）。

### 11.2 N2 并行多 attempt 🔶

- `BACKFILLED` 与亲和表必须**跨进程持久化**（现仅内存，generation++ 即清空，靠文件存在性兜底）。
- 回写加 per-`target` 锁：ThreadingHTTPServer 下两个 handler 并发写同一命名空间会破坏
  「目录内恰好 1 文件」与 `os.replace` 原子性。
- 命名空间目录已按 attempt 隔离，天然支持多路并发；瓶颈在远端实例数（配合 N1）。
- 验收：两个画布节点同时生成，两个 `<ns>/video_00001_.mp4` 各自唯一、两份都 delivered。

### 11.3 N3 四种输入 capability ✅已全部打通

实测矩阵（细节与取证见 `RESEARCH.md` §4.7）：

| capability | 主节点 | 接线 | 权重组 |
| --- | --- | --- | --- |
| t2v | `MiniMaxH3ImageToVideo`（不填帧） | — | `h3-lite-frame-model` |
| i2v | `MiniMaxH3ImageToVideo` | `first_frame=["114",0]` | 同上（frame 权重共用） |
| flf2v | `MiniMaxH3ImageToVideo` | `first_frame` + `last_frame` | 同上 |
| r2v | `MiniMaxH3ReferenceToVideo` | `ref_images.ref_image_0/1` ← `LoadImage` | `h3-lite-reference-model`（ref2va） |

**关键约束（写死在 shim 与画布之间）**：

1. capability 由**画布 Agent 判定**，LibTV 不决定；2 张图会在 r2v / flf2v 间自选 → 需指令显式声明模式。
2. `is()` 的 outputs 键允许集是 `{"92"}` ∪ {`LoadVideo` 节点}，产物项必须含 92；
   归一化对**全部** outputs 节点裁键（不只 92），否则 ref2v/flf2v 的缩略图项会被拒。
3. `ref_videos` / `ref_audios`（`LoadVideo`/`LoadAudio`）**尚未实链**——远端节点与权重已确认存在，
   缺的只是画布侧把视频/音频素材接进 referenceNodes 的路径。
4. 抽帧数量由 `hn()` 定量：`min(⌊(totalFrames-1)/5⌋, images?⌈15/4⌉:0, ⌊15/minClipSec⌋)`。

**遗留**：见上 3；以及 full 档位（§11.10）。

### 11.4 N4 伪造 `state/runtime.json`（把「补丁恒 ready」升级为自洽状态）🔶

按 `Kl()` schema 伪造（`RESEARCH.md` §4.6 末段）：
`{schemaVersion:2, releaseId:"h3-managed-v1-20260928", archiveSha256:<64hex>, expandedBytes>0,
  forkId:"comfy-v0.36.0-libtv-h3-v1", upstreamVersion:"0.36.0", installedAt:<ISO>, windowsNativeRuntime:<…>}`

收益：可撤掉补丁 #5/#6/#7（补丁面 11 → 8），并让「Turbo 加速档」「H3 能力」等安装态显示自洽。
成本：需同时造 `model-paths.json`/`.comfy-defaults` 与真文件哈希一致（`Me()` 校验 headSha256/tailSha256，
**真权重不在本机时无法完全自洽** → 结论：runtime.json 可伪造，模型哈希校验只能继续靠补丁 #8/#6）。
优先级：中（只在出现「尚未部署」文案时才必要）。

### 11.5 N5 流式产物回写 🔶

`_proxy()` 现在把整个响应 `read()` 进内存（实测 3 MB 无压力，远端出 4K/长视频会到几百 MB）。
改法：`/view?type=output` 走分块下载到临时文件（`chunked → write`），再 `os.replace`；
`_normalize_history()` 仍需完整 JSON（无法流式，可接受）。
**不要**对普通 API 响应做流式——`Content-Length` 必须重算，keep-alive 语义才能守住 §3.3。

### 11.6 N6 spawn 加速与上游韧性 🔶

- 25.7 s 的 spawn→ready 几乎全在 `/object_info`（1403 节点）。
  设计：把节点名列表缓存到 `local-h3/shim-nodes.json`（带 TTL 与上游指纹），冷启动直接读缓存；
  兜底序列（29 个 requiredNodes）保留为最后防线——已在 `fetch_nodes()` 里。
- 上游不可达：`/prompt` 会 502 → LibTV 侧 `generation-failed`。设计：在 shim 内对**未提交成功**的
  `/prompt` 做跨实例重试（配合 N1 亲和表）；一旦远端接受（拿到 prompt_id）就绝不重试，避免重复出片。
- shim 韧性：每个请求 handler 内 `try/except`，禁止全局退出（`os._exit(0)` 只允许在 stdin EOF 时）；
  崩溃 = `runtime-crashed`，代价是任务作废。

### 11.7 N7 版本漂移防线 ✅（判定已落地，流水线未落地）

LibTV 自动更新会覆盖补丁，comfy 远端升级会改 history 形状。

1. ✅ `verify_patch.py`（取代原设想的 `verify_installation.sh`）：锚点复用 `patch_asar.PATCHES`；
   多目标（解包 `main/` + 各 bundle 的 `app.asar`）逐个给 `PATCHED/PATCHABLE/AMBIGUOUS/DRIFT/MISSING-FILE`；
   chunk 哈希改名与受管 `python.exe`↔`shim.py` 漂移单列；`--record/--diff` 维护 `patch-baseline.json`
   （版本 + asar sha256 + 逐锚点状态）；`--apply` 仅在全部 `PATCHABLE` 时重放。
   ⚠️ 未覆盖：远端 `comfyui_version` 探测与 history fixture 复检——后者已挪到契约测试（§9）里跑真 `remote_history.json`。
2. pin 版本策略：把 `app-update.yml` 置只读/删除（需实测确认，不阻断更新流程则改为「更新后必重跑流水线」）。
3. ✅ 流水线脚本化：`patch/build.sh` = extract（每次从零）→ `verify_patch --dir` → `patch_asar.py` → pack 到
   `build/app.asar.patched` → `verify_patch --asar` 复检全 `PATCHED` → 跑 `tests/` 全部测试；
   `--deploy` 才装进 `/tmp/LibTV-P.app`，`--seed-bundle` 用于运行副本被清理后重建。任一步失败即停。

### 11.8 N8 调试落盘改为显式开关 🔶

`H3_DEBUG_DIR` 默认开 → 提示词全量落 `/tmp`。改法：从 sidecar 读 `"debug_dir": null|"<path>"`；
默认关；`history` 落盘改为带 prompt_id 后缀（现在被每次轮询覆盖，取证价值低）。

### 11.9 N9 契约回归测试补齐 ✅（上线前必须的三项已完成）

§9 缺口 1–3 已补齐（`tests/test_history_contract.py` / `tests/test_backfill_invariants.py` / `tests/test_upload_contract.py`，各 9 项，
直接 import `shim` 的 `_normalize_history` / `_normalize_upload` / `_backfill_outputs`；`tests/` 里用 `sys.path`
引导到 `../runtime`，跑法 `python3 tests/test_x.py`，无需 pytest）。守的是 §3.6/§3.7/§3.8 三条最脆的契约——都是「远端多一个键就把整条链路打挂」的形态。
产物回写用假上游（`ThreadingHTTPServer`）驱动，同时断言「被请求次数」，因此幂等与不重拉也是可证伪的。
剩余：`test_multi_upstream_routing.py`（等 §11.1）、真 app 冒烟脚本、通路 2 冒烟。

### 11.10 N10 full 档位与 Turbo 关闭 ⚠️/🔶

权重清单已由 `model-license-consent-store` 的 artifact 组坐实（§3.9），不再需要猜：
`edition:"full"` / `turbo:false` 需要远端池另有 BF16 全量权重与不带 turbo LoRA 的组合
（`minimax_h3_fl2va_bf16.safetensors` 66 GB 级）。
设计：用 `prompt.json` + artifact 组名生成「档位 → 权重清单」映射，做一次远端存在性自检
（`comfy-mcp` 的 `search_models`/`check_models` 经 8188 即可枚举），缺哪些再决定是否 scp。
VRAM 24 GB 下 full 是否跑得动属实测问题，不作设计承诺。

⚠️ 顺带修正一处早前误记：Turbo 开关**不会**改变模型文件名（只切 LoRA 挂载与否），
所以「Turbo 关闭 → 模型名变化」的推断不成立；真正的变化是采样步数与是否需要 turbo LoRA 文件。

---

## 12. 未决问题（需要拍板）

| # | 问题 | 现状 | 建议 |
| --- | --- | --- | --- |
| 1 | 是否把通路 2（`proxy.py` + background 键）纳入同一启动器 | ✅ 已定：统一入口 `ctl.py`（CLI 内核 + TUI 薄壳），`proxy.py` 用 LaunchAgent 常驻；通路 1 的 shim 仍由 LibTV 自己 spawn，启动器只体检不代管 | 只读部分已落地（§8.6）；写操作子命令与 `ctl install-service` 待实现 |
| 2 | `launch_comfyui`/`stop_comfyui` 这两个 MCP 工具会不会在 Mac 本机误起真 ComfyUI | 已确认 `stop` 打到 pid=1 无害；`launch` 应避免 | agent 侧提示词禁用，或 comfy-mcp 补丁隐藏这两个工具 |
| 3 | 通路 2 的载荷是否需要本地固化 | 两源现取现用（画布导出 UI 件 / comfy 模板库，§2.4），已无本地链路库 | 要「已在远端跑通」的可复现链时，用 `fetch_template` + `set_workflow_slot` 现场生成；不维护本地 workflow 库 |
| 4 | LibTV 云 API（tts/人声分离/云端擦除）是否代理 | 未调研 | 另立一条线，不并入本架构 |
| 5 | 受管 `outputs/` 的历史产物清理策略（已累积 4 个命名空间、~11 MB） | 未清理 | 交付后可清；注意主进程不读它，只认 delivered 副本 |

---

## 13. 术语与符号对照

| 本文术语 | asar 内符号 / 位置 | 说明 |
| --- | --- | --- |
| 托管环境 | `local-h3-startup-dependencies-*.js` | 本机 H3 私有 ComfyUI fork 的安装/启动/校验主体 |
| 平台闸 G1 | `model-license-consent-store-CMsG-xoa.js` `ea` = `isLocalH3SupportedHost` | `win32` 判定 |
| GPU 闸 G3 | `li` / `Wr` / `verifyAccelerator` | `e.gpu()` kind 判定 |
| 安装态 G4 | `Fe`（runtime）、`Me`（模型组）、`Kl`（runtime.json schema） | headSha256/tailSha256 校验 |
| Guardian 报告 | `hf`（校验）、`ff`（序列化）、`pf`（nodes 升序）、`uf`（键序） | attestation 侧 |
| 连接握手 | `nf` + `Qu` / `Qn` | challenge/proof、keep-alive 绑定 |
| 健康校验 | `qu` | `/system_stats` 四闸 |
| history 校验 | `is` / `be`（拒绝）/ `Ar`+`Sr`（digest）/ `Te`（键集）/ `Zo`（文件名） | §3.6 |
| 产物落盘判据 | `ic` | nlink==1、0600、目录内唯一 |
| 完成凭证 | `Ar(["h3-authenticated-history-v1", operationId, outputNamespace, runtimeGeneration, promptId, graphDigest, fileName])` | 文件名不可改写 |
| 接口白名单 | `nf()` | 隧道内只放行 5 个 GET + `POST /upload/image` |
| 上传归一化 | shim `_normalize_upload()` | 顶层恰好 `name/subfolder/type`；`asset` 不完整则整个丢弃（原生多带 `preview_url`） |
| 素材上限 | `rt`=`LOCAL_H3_INPUT_LIMITS` / `Kt`（槽位数 9/3/3） | `Br`=prompt 优化 body 64 KiB、`Yt`=上传响应读取 64 KiB，两者不同用途 |
| capability 主节点 | `Ia`（模板槽：`r2v.images` 等）、`hn()`（抽帧数） | §11.3 |
| 通路 2 提交层 | comfy-mcp `_run_comfy(...)` → `comfy run --workflow` / `workflow slots` / `templates` | 35 工具，不实现 HTTP |
| 通路 2 地址解析 | comfy-cli `resolve_target()`：`background` 键（jobs 族）vs 硬编码 `127.0.0.1:8188`（models 族） | 后者是 `proxy.py` 的存在理由 |
| 上游集群 | `10.203.3.52:8000/8001/8002`，共享池 `C:\Users\Lenovo\ComfyUI-Shared\models\` | 配置入口 `local-h3/shim-upstream.json`（§2.3）；选路见 §11.1 |

### 仓库布局（2026-12-28 重组）

原则：**仓库只放源与文档；二进制原版、打包产物、app bundle 一律不进仓库**，
解包树与运行副本只在 `/tmp`。已 `git init`，`vendor/`、`build/`、`reference/app.asar.unpacked.orig` 被 gitignore。

```
LibTV-Local-Proxy/
├── ctl.py       统一入口：doctor / status（只读体检与现场，见 §8.6）
├── docs/        DESIGN.md、RESEARCH.md
├── runtime/     shim.py（→ 受管 python_embeded/python.exe）、proxy.py（通路 2 转发器）
├── patch/       patch_asar.py（11 处锚点，单一事实源）、verify_patch.py、build.sh、patch-baseline.json
├── tests/       test_guardian.py + 三个契约回归（sys.path 引导到 ../runtime）
├── reference/   local-h3-startup-dependencies-CcR-3RAh.js（逆向参考）
├── vendor/      app.asar.orig            41,976,023 B 原版备份（gitignore）
│   └── app.asar.orig.unpacked → /Applications/LibTV.app/Contents/Resources/app.asar.unpacked
│                                （asar 的 unpacked 约定按文件名配对，缺它 extract 会 ENOENT）
└── build/       app.asar.patched         唯一补丁产物（gitignore）
```

不在仓库里的三处：`/tmp/libtv_asar`（解包树）、`/tmp/LibTV-<字母>.app`（真正跑着的打过补丁的 bundle，
**名字会变、可能多个并存**，见 §8.6）、`~/Library/Application Support/LibTV/local-h3/`（受管安装树，含部署后的 shim）。

| 文件 | 角色 | 状态 |
| --- | --- | --- |
| `ctl.py` | 统一入口（CLI 内核；TUI 以后只是它的薄壳） | ⚠️ 只读的 `doctor`/`status` 已实现并跑通（§8.6）；`build/up/launch/down/rollback/install-service/tui` 未实现 |
| `runtime/shim.py` | 运行时替身（反代 + 协议 + 回写） | ✅ 已部署（受管 `python.exe` = shebang + 本文件全文，2026-12-28 校验无漂移） |
| `runtime/proxy.py` | 通路 2 `models` 族的必经转发器（硬编码 8188） | ✅ 已验证（`search_models` 最高频，6 次调用）；⚠️ 当前未运行 |
| `patch/patch_asar.py` | 11 处门禁补丁（锚点单一事实源） | ✅ 已应用 |
| `patch/verify_patch.py` | 补丁漂移防线（§11.7） | ✅ 多目标判定 + 基线 diff + `--apply`；实测 4 个目标无漂移 |
| `patch/build.sh` | 补丁流水线（§11.7 第 3 步） | ✅ 从零解包 → 判定 → 打补丁 → 打包 → 复检 → 测试；`--deploy` 显式装副本 |
| `patch/patch-baseline.json` | 已知good 基线（版本 / asar sha256 / 逐锚点状态） | ✅ 2026-12-28 记录（1.1.21-1300） |
| `tests/test_guardian.py` | 协议回归基线 | ✅ 全绿（spawn `../runtime/shim.py`，走真远端 `10.203.3.52`） |
| `tests/test_history_contract.py` | §3.6 契约回归 | ✅ 9 项全绿（含 `/tmp/h3_probe/remote_history.json` 真 fixture 复检） |
| `tests/test_upload_contract.py` | §3.8 契约回归 | ✅ 9 项全绿（含 `upload_raw.json` 真 fixture 复检） |
| `tests/test_backfill_invariants.py` | §3.7 回写不变量 | ✅ 9 项全绿（假上游 `ThreadingHTTPServer`，断言请求次数） |
| `vendor/app.asar.orig` | 原版备份（41,976,023 B） | ✅ 回滚基线（不进 git） |
| `build/app.asar.patched` | 唯一补丁产物 | ✅ 逐锚点 `PATCHED`（不进 git） |
| `reference/local-h3-startup-dependencies-CcR-3RAh.js` | 逆向参考副本 | 只读参考 |

⚠️ 原 `LibTV-patched/`（含 1.0 GB 残破 bundle）已删除；产物迁到 `build/app.asar.patched`。
