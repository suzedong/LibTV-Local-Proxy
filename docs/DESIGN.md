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
| 运行时替身层 | `shim.py`（部署为 `python_embeded/python.exe`） | Guardian 协议应答、反代、`/system_stats` 改写、history 归一化、产物回写、多实例选路与亲和（§11.1） | 不做排队/抢占（只读探测选最闲的）、不改 graph、不注册节点 |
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
├── shim-upstream.json                # 🔶 sidecar 指定上游集群（当前不存在 → 用内置三实例默认，见 §11.1）
└── shim-routes.json                  # ✅ 亲和表（prompt_id / client_id / 产物坐标 / 素材归属 / 已回写命名空间），0600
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
| `h3-observation-failed {failures:1}` **只在收尾时一条**，几秒后 attempt 仍 `succeeded` | **不是契约违规**：观测 = `GET /history/<promptId>`（asar offset 14772420：`withGenerationClient(... request("GET", "/history/"+promptId))` → `is(nt(d,xs), c)`），而「完成的那次轮询」要在响应前把产物从远端拉回落盘（§3.7 / D9）——4 MB 局域网传输超过了主进程给单次观测的超时。主进程按 `failures` 计数、下次成功即归零，只有连续到阈值才 `h3-observation-abandoned` → `generation-failed`。`ctl smoke` 把它算进「主进程侧失败码」→ 判 ❌，**判定要看 `failures` 是否为 1 且无 `h3-observation-abandoned`** | attempt #22：观测超时 11:57:13.809Z → shim `output.backfilled` 4,400,855 B + `/history` 200 在 11:57:15.002Z（+1.19 s）；#23：12:14:34.746Z → 12:14:35.370Z（+0.62 s）；异常 `LocalH3RuntimeUnavailableError: H3 受管 Runtime 暂时没有响应`，栈顶在 Timeout 回调 |
| `h3-task-runtime-crashed reason:"runtime-crashed"` | 任务 running 时 `pkill` 掉 shim（部署时机错） | `main.log` |
| `H3_INTERRUPTED` | 上游或本机被打断 | 同上 |
| `H3_TARGET_NOT_LOCAL_NODE` | 重试指向了非本地 H3 节点（agent 选错节点） | 同上 |
| 卡在 `spawned` 不进 `ready` | attestation framing/键序/nodes 升序不合法；或 `close(3)` 缺失 | 事件流里有 `attestation.built` 却没有 `attestation.sent` → 就是这条；traceback 看 `h3-shim.err.log`（§7.1） |
| challenge 后立刻断连 | 响应带 body 或凭证放错位置（必须在 header） | `test_guardian.py` 步骤 3 |
| `generation-failed`（远端） | 远端缺同名权重 / 节点缺失 | `/tmp/h3_probe/prompt.json` 对照远端模型池 |
| 上传后**提交即失败**、无 running 任务 | `/upload/image` 响应顶层键或 `asset` 键集不合法（原生多带 `asset.preview_url`） | `/tmp/h3_probe/upload_raw.json` vs `upload.json` |
| 产物在受管目录但画布无资产 | `delivery` 未跑（nlink/权限/多文件破坏 `ic()`） | `ls -l@ outputs/<ns>/` |
| `h3-runtime-vram-headroom-skipped {reason:"missing", vramTotalsMib:null}` 每次 runtime 启动一条 WARN | **不是故障，macOS 上必然出现**：这条来自启动前的「显存余量」优化（给 `prepareLaunch` 传 headroom GiB），数据源是主进程对**本机**的 NVIDIA 探测，跟 shim 的 `/system_stats` 改写无关。asar 里 `readVramTotalsMib:()=>r.hostProbe.vramTotalsMib()`，而 `vramTotalsMib:()=>r.kind==="measured"?r.vramMibByCard:void 0`；探测只在 `platform==="win32"` 触发（`forceReprobe` 与 `l()` 都以 win32 为前提），Mac 上永远停在未测 → `void 0` → `reason:"missing"`。跳过只是不传那个 GiB，启动照常（`verifyAccelerator` 只等 `hostProbe.ready()`） | asar offset 14906796 / 10269039；`main*.log` 里该 msg 与 `h3-runtime-vram-headroom-applied` 从不共存 |
| 服务装载后端口仍空：`launchctl print … state = spawn scheduled`、`last exit code = 2`，`logs/proxy.err.log` 刷 `can't open file '…/runtime/proxy.py': [Errno 1] Operation not permitted` | plist 把服务指向仓库路径，而 `~/Documents` 归 TCC 管 —— launchd 起的后台进程没有「文稿文件夹」授权，KeepAlive 于是变成每 15 s 一次的失败重试 | `install-service` 现在把 `proxy.py`+`shim.py` 同步到 `local-h3/proxy/` 再跑（§11.11 3） |

取证点（当前默认开启，见 §11.8）：

```
~/Library/Application Support/LibTV/logs/h3-shim.log    # shim 事件流（JSONL，schema 同主进程）
~/Library/Application Support/LibTV/logs/h3-shim.err.log # shim stderr / traceback（此前完全丢失）
~/Library/Application Support/LibTV/logs/h3-proxy.log    # 通路 2 转发器事件流
/tmp/h3_probe/prompt.json   # 实际提交的 graph（含模型文件名、filename_prefix、节点 id 前缀 105:/140:）
/tmp/h3_probe/history.json  # 归一化后的 history（注意每次轮询覆盖）
/tmp/h3_probe/upload.json   # 归一化后的上传响应；upload_raw.json = 上游原始（对照 asset）
~/Library/Application Support/LibTV/logs/main.log   # 结构化事件（seq/scope/data）
~/Library/Application Support/LibTV/local-h3/state/tasks/<attemptId>.json
```

### 7.1 日志与可观测：一份事件流，TUI 与人/AI 看同一份

关键事实：**主进程日志本来就是 JSONL**，字段是
`ts / seq / lvl / src / scope / msg / sid / pid / data`，`scope=host.local-h3.*` 的事件里带着
`claim / generation-progress / tasks`（`operationId`、`attemptId`、`phase`、`reused`、`unusable`、`reason`）。
所以可观测层的正确做法不是我方再发明一套格式，而是**对齐它**：合流只需要一个解析器。

| 事件流 | 写入者 | 说明 |
| --- | --- | --- |
| `…/LibTV/logs/main*.log` | 主进程（只读，不能改） | 5 MB × 轮转；90% 是 `product.business` 网络噪声 → 按 scope/msg 白名单过滤 |
| `…/LibTV/logs/h3-shim.log` | shim | 结构化事件流；与主进程同目录，一次 tail 就能跨进程看因果 |
| `…/LibTV/logs/h3-proxy.log` | proxy | 同上（`src=proxy`、`scope=local.h3.proxy`） |
| `…/LibTV/logs/h3-shim.err.log` | shim | `sys.stderr` 兜底，traceback 落这里。**此前 shim 崩溃是不可见的**：实测 main.log 里 `[shim]` 行 0 命中，spawn 时的 stderr 不被主进程落盘 |
| `/tmp/h3_probe/*` | shim 调试落盘 | 请求/响应原文（含提示词），只用于取证，见 §11.8 |
| `local-h3/state/tasks/*.json`、comfy-cli `jobs/*.json` | 主进程 / comfy-cli | 权威快照但无时序，用来交叉验证 |

事件格式定义住在 `runtime/shim.py` 里而不是单独文件 —— 受管 `python.exe` = `shebang + shim.py 全文`，
**shim 必须是单文件**；`proxy.py` 用 `shim.make_emitter(path, src, scope)` 复用同一份格式，避免两处漂移。
5 MB 轮转（与主进程同量级）。`H3_LOG_DIR` 可重定向 —— **测试必须重定向**，否则回归事件会混进生产证据；
`ctl.py` 认同一个开关，因此可以用 fixture 目录直接冒烟 `tail`/`explain`（不必起真 app）。

⚠️ 时间戳：两套日志的 `ts` 都是 **UTC 带 `Z`**（实测 `main*.log` / `renderer.log` 里 `+08:00` 出现 0 次），
但 `ctl.py` 显示的是本地钟，所以**绝不能拿显示出来的本地时间和原始 `ts` 字符串比**（会差 8 小时）；
窗口过滤与排序一律先经 `ctl._epoch` 归一到 epoch（它也兼容带 `+08:00` 偏移的写法，防上游改格式）。

shim 侧事件（`scope=local.h3.shim`）与 §7 失效表的对应关系：

| 事件 | 意义 / 对应 §7 哪一行 |
| --- | --- |
| `start` / `bootstrap` / `nodes.fetched` / `attestation.built` / `attestation.sent` / `attestation.fd3_failed` | 运行时活着、认领走哪条通道；缺 `attestation.sent` → 补丁在但认领失败 |
| `http.request`（`path` 归类，不带原始 query） | 取代 access log；一眼看出是 app 还是 comfy-cli 在打 |
| `prompt.submitted` / `prompt.rejected` | 提交即失败（契约）→ §7 第 5 行 |
| `history.normalized`（`dropped_keys`）/ `upload.normalized`（`asset_dropped`） | **补丁在起作用的直接证据**：裁掉 `id`/`metadata`、丢弃不完整 asset → §7 第 1、3 行 |
| `output.backfilled`（`bytes`、`sha8`）/ `output.fetch_failed` | 产物有没有落到本地 → §7 第 1、4 行 |
| `upstream.error` | 远端不通 → §7 第 6 行 |
| `heartbeat`（30 s） | 没有心跳就分不清「空闲」与「死了」；`data` 带累计计数与最近 promptId |

proxy 侧：`start` / `listen` / `connection.closed`（上下行字节 + 秒数）/ `upstream.unreachable` / `heartbeat`（60 s）。

读接口（全部只读）：

```
python3 ctl.py tail --since 30m --level warn --json     # 合流三个源，main 走白名单；--follow 实时
python3 ctl.py tail --attempt <attemptId 或 operationId>
python3 ctl.py explain --since 60m                      # 事件流 × 任务台账 × §7 表 → 根因候选 + 证据
```

`explain` 首次运行就抓到三类假象：

- `start` 事件带 `host_spawned`（= 有没有拿到 `--output-directory`）。不带 = **不是主进程 spawn 的 shim**
  （手工或测试起的）→ 它的 400 / 回写事件不能当生产证据；但这本身是危险信号：手工起 shim 会与受管实例抢同一个 `local-h3`。
- 归属用**全量** `start` 判（shim 可能跑很久，`start` 落在 `--since` 之外），证据仍按窗口取；
  没有对应 `start` 的 shim 事件（单测在进程内直接调函数留下的）一律剔除 —— 否则 `explain` 会把回归测试
  报成「✅ 产物回写本地 N 次」这种假证据。剔除条数会作为 INFO 显式说出来，不静默吞掉。
- 同一 attemptId 上「产物观测失败」与「runtime 崩溃」常同时出现 → 同源，别当两个故障查。
- 主进程还有 `h3-runtime-vram-headroom-skipped`：显存余量不足时**任务压根没起**，现象上像"卡住"。

⚠️ 改完 `runtime/shim.py` 后受管副本仍是旧的 → `ctl doctor` 报 `受管 shim … DRIFT`；
新事件流要在受管环境生效必须按 §8.2 重部署 + pkill（只在无 running 任务时做）。

---

## 8. 部署与回滚

### 8.1 asar 补丁（一条命令）

```
./patch/build.sh                  # extract → verify → patch → pack → verify → 测试，产物 build/app.asar.patched
./patch/build.sh --deploy         # 再把产物装进运行副本 /tmp/LibTV-P.app（重启 app 才生效）
./patch/build.sh --seed-bundle    # 运行副本被 /tmp 清理后，从 /Applications/LibTV.app 重新复制一份
# 推荐入口：python3 ctl.py build [--deploy [--seed]] [--dry-run|--json]
#   同一条流水线，但跑完强制 verify_patch 复检产物、让 --deploy 的目标与 running 闸对齐，
#   并顺带部署受管 shim（§8.2）——见 §8.6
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
# 等价入口：python3 ctl.py build —— 备份旧部署体(build/python.exe.prev-HHMMSS) → 写 shebang+全文
#   → 0 running 才 pkill → verify_patch 复检；只改 shim 不想重打 asar 时别手搓 cp
```

⚠️ 严禁在任务 running 时 pkill（→ `H3_INTERRUPTED` / `runtime-crashed`）：`ctl build` 与
`ctl down --shim` 都在 pkill 前调 `assert_no_running()`，有 attempt 未落终态直接 `exit 1`。
重载开关只有一个——pkill 让主进程 `generation++` 自己重新 spawn；**手工 spawn `python.exe` 会与受管实例抢同一个 `local-h3`**。

改完 `runtime/shim.py` 只要没跑这一段，受管副本就还是旧版：`ctl doctor` 会报
`受管 shim == runtime/shim.py  部署副本过期 {DRIFT}`，而且 §7.1 的事件流在生产里是空的
（`ctl tail --src shim` 只能看到测试/手工 spawn 的残留）。`python3 ctl.py doctor` 末尾会直接告诉你能不能安全重部署。

### 8.3 指定上游实例 / 集群

sidecar 优先级 **高于**内置默认；两种形态都认（旧的单值形态 = 钉死一台）：

```
# 集群 + 策略（默认 policy=vram_free：空闲优先，再比显存）
cat > "$HOME/Library/Application Support/LibTV/local-h3/shim-upstream.json" <<'JSON'
{"upstreams":[{"host":"10.203.3.52","port":8000},
              {"host":"10.203.3.52","port":8001},
              {"host":"10.203.3.52","port":8002}],
 "policy":"vram_free"}
JSON

# 钉死一台（排障时用；等价于集群只有它 + policy=fixed，不再探测）
cat > "$HOME/Library/Application Support/LibTV/local-h3/shim-upstream.json" <<'JSON'
{"host":"10.203.3.52","port":8001}
JSON
```

没有 sidecar 时用内置三实例默认（`10.203.3.52:8000/8001/8002`，`policy=vram_free`）——
即「本机 H3」不再固定落在 `:8000`。要退回单实例行为就写上面那份「钉死一台」。
亲和表 `shim-routes.json` 删掉即可强制重新选路（下次生成前删；正在跑的那次会走探测恢复）。
环境变量 `H3_SHIM_UPSTREAM[_PORT]` 只在手工/测试 spawn 里有意义（主进程会清洗环境），
且它 = 钉死单实例；测试还必须设 `H3_ROUTE_FILE` 隔离亲和表，否则会把假路由写进受管目录。

### 8.4 回滚

```
cp vendor/app.asar.orig /tmp/LibTV-P.app/Contents/Resources/app.asar
rm -rf "$HOME/Library/Application Support/LibTV/local-h3"   # 清掉伪造安装树
```

入口是 `python3 ctl.py rollback [--bundle APP | --all] [--allow-running] [--purge --i-know-what-im-doing=…]`：

- 回滚前先把副本里的**补丁版** asar 备份到 `build/app.asar.patched.from-<副本名>-HHMMSS`（回滚本身可再撤销）。
- 目标副本在跑 → 默认拒绝（asar 换了不会重载），`--allow-running` 才放行，且仍要求 0 running。
- `rm -rf local-h3/` 只在 `--purge` + 非空 `--i-know-what-im-doing` 时登记执行，并要求 0 running、无副本在跑。
- 回滚后那个副本**不能再开**（原版 = `runtime-start-timeout`）：要么回到 `/Applications` 原版（放弃本机 H3），
  要么 `python3 ctl.py build --deploy` 重打补丁。

### 8.5 通路 2（comfy-mcp）

```
# ① run/jobs/workflow/templates 族：写 background 键（无需本机 ComfyUI）
#    …/canda/data/plugins/public/comfyui/home/Library/Application Support/comfy-cli/config.ini
background = (10.203.3.52, 8000, 1)      # pid=1(launchd) 恒存活 → 键不会被清除

# ② models 族：必须让 8188 有服务
python3 ctl.py up                            # nohup 常驻 + 按端口确认；等价于下面这行
python3 runtime/proxy.py --multi           # 8188/8189/8190 → 8000/8001/8002
python3 ctl.py down                          # 只停 proxy（不碰 shim）
```

⚠️ agent 侧禁用 `launch_comfyui`/`stop_comfyui`（会在 Mac 上试图操作本机 ComfyUI；已实测 `stop` 打到 pid=1 无害）。

### 8.6 统一入口 `ctl.py`：CLI 内核 + TUI 薄壳

两条通路同时用时，需要先把「谁负责什么」讲清楚，否则启动器会变成第二个要维护的运行时：

| 产物 | 生命周期 | 谁启动它 |
| --- | --- | --- |
| `patch/patch_asar.py` + `patch/build.sh` | 只在构建期存在，运行时不参与 | 人（或 `ctl build`） |
| `runtime/shim.py` | 随主程序生灭，端口随机、只在隧道内可达 | **LibTV 主进程**（作为约定的 `python_embeded/python.exe` spawn） |
| `runtime/proxy.py` | 需要常驻，唯一我方要长期持有的进程 | `ctl up`（nohup）→ 以后 `ctl install-service` |

补丁不是「打完就完」：自动更新会覆盖 asar，`/tmp` 里的补丁副本会被清理，所以补丁必须当作**可重放的配方**看待，
每次使用前用锚点判定 + sha256 校验，而不是假设它还在。

已实现的**只读**部分：

```
python3 ctl.py doctor [--json]    # 体检，有 ERR 时 exit 1：锚点存活、产物 vs 正在跑的副本、
                                  #   vendor 基线 vs 已安装原版、受管 shim vs 工作区、proxy 是否在听、
                                  #   comfy-cli background 键、远端 3 实例健康 + 显存、running 任务计数
python3 ctl.py status  [--json]   # 现场：/tmp 补丁副本及谁在跑、进程、本机端口、最近 attempt、
                                  #   最近 comfy job、日志体积
python3 ctl.py tail    [--json]   # 合流事件流（shim / proxy / 主进程白名单），--since/--level/--follow
python3 ctl.py explain [--json]   # 事件流 × 任务台账 × §7 失效表 → 根因候选 + 证据行（AI 的入口，见 §7.1）
```

已实现的**写操作**（每个都吃 `--dry-run`：打印的就是将要执行的同一条命令；`--json` 只输出计划、不执行）：

```
python3 ctl.py generate [--prompt TEXT] [--appear 180 --wait 600] [--no-wait] [--dry-run] [--json]
                      # 可重放的「点画布」（§9）：辅助功能枚举窗口 → 认画布 Agent 输入框（描述含「输入 @ 引用节点」
                      #   + 右下「发送」几何配对）→ 聚焦 → 剪贴板粘贴 → Return；闸：令牌、无 running 任务、
                      #   有在跑的补丁副本、class+坐标二次校验、粘贴读回、「发送」贴完变亮。
                      #   之后按台账 ordinal 追新 attempt 到终态；契约判定仍交给 smoke。会创建真实任务
python3 ctl.py build   [--deploy [--seed]] [--bundle APP] [--no-shim]
                      # = ./patch/build.sh（extract→patch→pack→锚点复检→4 个测试）
                      #   跑完强制 verify_patch 复检产物；产物 sha ≠ 运行副本 → 只提示，必须显式 --deploy
                      #   --deploy 会把选定的运行副本经 LIBTV_RUN_BUNDLE 传给 build.sh（闸与覆盖同一个目标）
                      #   默认顺带部署受管 shim（shebang + runtime/shim.py 全文，先备份旧部署体）
python3 ctl.py up      [--multi | --no-multi --port P --target H:PORT]
                      # 起 proxy.py --multi（通路 2 models 族必经件），nohup detached + pid 文件；
                      # 成败一律按 8188/8189/8190 端口判，pid 文件只用于展示；已全听则 no-op
python3 ctl.py launch  [--bundle APP] [--force] [--wait SEC]
                      # 只 open 动态发现的补丁副本；随后按可执行路径确认主进程真的起来了
python3 ctl.py down    [--shim]       # 只停 proxy；pkill shim 必须显式 --shim
python3 ctl.py rollback [--bundle APP | --all] [--allow-running] [--purge --i-know-what-im-doing=…]
                      # 把 vendor/app.asar.orig 拷回副本（先备份补丁版 asar 到 build/）；
                      # 清受管安装树 local-h3/ 是破坏性操作，必须 --purge + 非空 --i-know-what-im-doing
```

§8.6 末段那五条规则全部落成代码级断言（不是「靠人记住」），违反即 `exit 1` 并说明原因：

| 规则 | 落点 |
| --- | --- |
| 绝不从 `/Applications/LibTV.app` 启动 | `do_launch` 先按 realpath 判 `/Applications/` 前缀 → `Refused`；`--bundle` 也必须能在 `bundles()` 里命中，所以已安装原版永远当不了运行副本 |
| 只从打过补丁的副本起 | `patched_bundles()`：逐副本跑 `verify_patch --json`，锚点不全者不可启动（vendor 回滚后的副本仍叫 `LibTV-*.app`，光看名字会被骗） |
| 有 running 任务时拒绝 pkill shim / 拒绝重部署 | `assert_no_running()` ← `running_tasks()`（与 `doctor` 同一个判据）；被 `gate_deploy`、`deploy_shim`、`down --shim`、`rollback --purge` 调用 |
| 绝不手动 spawn shim | `up`/`launch` 都不碰 `python.exe`；重载只走 `_reload_shim()` 的 `pkill`（主进程 `generation++` 后自己 spawn）；`proxy_pids()` 的正则刻意不匹配 `python_embeded/python.exe` |
| 产物 sha ≠ 运行副本 → 先提示再 `--deploy` | `build` 末尾打印两侧 sha 差；只有 `--deploy` 才覆盖；`launch` 也会提示「用的是旧补丁」 |
| 额外：别改正在跑的副本 | `gate_deploy` 第二道闸：目标副本有 pid 在跑 → 拒绝（asar 换了不会重载）；`--all`/`--purge` 同闸 |
| 绝不碰远端 `launch_comfyui`/`stop_comfyui` | `ctl` 全程不连 MCP/agent 侧；远端只读 `/system_stats`（`system_stats()`） |

首次跑就抓到真问题（说明这层只读体检值得存在）：

- 补丁副本名会漂（`/tmp/LibTV-P.app` → 实测同时并存 `M`/`N`/`O`/`P` 四个，asar 都是 `…6c3182ae`），
  而当时在跑的是 `LibTV-N.app` → 体检与状态必须**动态发现副本**，不能硬编码路径
  （`ctl.py` 与 `verify_patch.py` 的 `ASAR_CANDIDATES` 都已改成 glob `/tmp` + `/private/tmp`）。
- 仓库产物 `build/app.asar.patched`（`…5efe0a67`）≠ 正在跑的副本（`…6c3182ae`），差在一次性 `[H3DBG]` 探针 → `--deploy` 才能拉平。
- `/Applications/LibTV.app` 逐锚点 `PATCHABLE`（未被自动更新污染，符合预期）。
- `proxy.py` 三个端口都没在听 → 通路 2 的 `models` 族此刻必然失败，通路 1 不受影响。
- 远端 8002 只剩 1.0/24.0 GB 显存 → 两条通路同时提交会在同一张 4090 上排队。

`doctor`/`status`/`tail`/`explain` 全部只读：不改文件、不重启进程、不碰远端。
写操作的 `build/up/launch/down/rollback` 已按上表把五条规则落成断言（实测：`launch --bundle /Applications/LibTV.app`
→ `拒绝 launch`；`rollback --purge` 不带确认 → `拒绝 rollback`；`build --dry-run`/`up --dry-run` 只打印命令）。
冒烟判定已脚本化（`ctl smoke`，§9 2）、「可重放的生成」也已脚本化（`ctl generate`，§9）——
判定与触发现在是一条链：`ctl generate` 点画布、追台账到终态，`ctl smoke --attempt N` 判契约。
`ctl snapshot` / `ctl tui`（§11.11 4）与常驻服务 `ctl install-service` / `uninstall-service`（§11.11 3）已落地：
通路 2 现在由 LaunchAgent 常驻（`RunAtLoad` + `KeepAlive`），重启机器不用再手工 `ctl up`；
服务跑 `local-h3/proxy/` 里的副本 —— 仓库在 `~/Documents` 下，launchd 起的进程读不到（§7）。

### 8.7 MiniMax Design L1（独立产品线，不属于 LibTV 两条通路）

`runtime/design_proxy.py` 把 Design 插件固定访问的 `127.0.0.1:18188` 转到
`10.203.3.52:8000-8002`。它不是 LibTV shim 的第三种运行形态，不做 guardian、history 归一化、
产物回写或云 API 转换；除 `GET /system_stats` 的 `system.argv`（`--base-directory`/`--port`）外，
HTTP 与 WebSocket 均透传，并处理插件所需 CORS/PNA。`/api` 前缀只用于内部选路与响应改写，
转发仍保留原始 `self.path`。远端会对 `Sec-Fetch-Site: cross-site` 返回 403 空响应，
因此 HTTP 与 WS 上游请求都剥离该头，浏览器侧 CORS/PNA 响应头由代理补齐。

```bash
python3 ctl.py design-up [--prepare-only] [--upstream H:PORT ...]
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
`current.json` 时创建；已有版本漂移或真实安装缺 `.ready` 会拒绝接管。`design-down` 只杀
`design_proxy.py`，恢复/删除我方 `backend-state.json`；`--purge-state` 只删带
`managedBy=libtv-local-proxy` 的 `current.json/.ready`，始终保留 `userdata/`。

事件流为 `<data-dir>/design-proxy.jsonl`，stdout/stderr 为 `design-proxy.out.log`。
亲和映射只在内存，且不聚合 `/queue`、不复制上传；当前承诺边界是单 Design 编辑器/单 client。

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

`enable-all` 只代表 **installed**；网关另查各 template 的 `modelDependencies`。
`preflight-enable` 在 `<data-dir>/h3-preflight-models/` 为 `DESIGN_ALL_DEPENDENCIES` 中的
26 个唯一依赖补齐带 marker 的最小合法 safetensors（1 个 F32 张量、4 字节数据），并把该目录加入
`model-paths.json` 的 `directories`；原配置备份为 `model-paths.json.libtv-h3-preflight-backup`。
它不是真实权重，只通过桌面存在/完整性检查；实际执行仍由远端提供模型。fal LoRA 不使用 marker；
2026-12-28 已把真实 LoRA 放入 `<data-dir>/h3-preflight-models/loras/` 供桌面扫描。
`preflight-disable` 只删除带本实现 marker 的文件，同名真实文件（含 LoRA）保留；
不会改动 `activeDirectory`。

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
不能把本地 ready 当作可生成；缺失清单、SHA 和体积见 `RESEARCH.md`。

画布卡片的两次 `/run` 均未到达
ComfyUI `/prompt`；但经明确授权后，2026-12-28 使用 T2V `workflow_id` 调用
`/api/internal/sessions/{runtimeSessionId}/run-comfyui-workflow` 直达成功：一次 `POST /prompt`
到 `10.203.3.52:8001`，远端 `success`，`/view` 下载后在 v3 画布物化 MP4 并创建视频节点。
这验证了 direct run 全链，不代表画布箭头的 ack 断链已修复，也未验证 I2V/R2V/LoRA。
请求号与现场证据见 `RESEARCH.md` §6.5。

---

## 9. 测试策略

| 层 | 现有 | 覆盖 | 缺口 |
| --- | --- | --- | --- |
| 协议 | `test_guardian.py` ✅ | bootstrap / attestation（framing、键序、升序、nodes⊇、HMAC） / challenge 空 body+头凭证 / keep-alive socket 钉定 / `qu()` 四闸 / `POST /prompt` 透传 / WS 101 | — |
| 契约 | `test_history_contract.py` ✅ 9 项 / `test_upload_contract.py` ✅ 9 项 / `test_backfill_invariants.py` ✅ 9 项 / `test_multi_upstream_routing.py` ✅ 21 项 | §3.6 产物项恰好三键、`LoadVideo` 类节点同样裁键、合规响应字节不变、幂等、非 JSON 原样透传、真 `remote_history.json` fixture 复检、`outputs` 节点 id ⊆ `{92}∪LoadVideo`；§3.8 裁 `asset.preview_url`、未知顶层键丢弃、`asset` 残缺整体丢弃、真 `upload_raw.json` 复检；§3.7 0600 + nlink==1 + 命名空间目录唯一 + 临时文件不落 `outputs/` 内 + 已回写不重拉 + 404 不留半成品；§11.1 亲和（prompt/client/artifact/assets/graphs 五张表 + 重启回读）、选路（空闲优先再显存、不可达跳过、2 s 探测缓存、`fixed` 不探）、`/upload` fan-out 与撞名剔除、裸 `/history` 聚合、`/system_stats` 仍只改 4 字段；§11.2：两个 attempt 同时在飞互不串、八个 handler 并发轮询只落一份成品；§11.1.8 同流同卡（权重签名口径、`queued<=STICKY_MAX_QUEUE` 逃生阀、`/ws` 也认签名） | **2026-12-28 实测的契约缺口**：远端 0.49.3 的 `/history` 原生带 `outputs[].id`/`metadata`（#19 10:24:09Z、#20 10:36:00Z 各一次 `history.normalized{dropped_keys:[id,metadata], bytes:171}`），正是主进程 `is()` 会拒的形态，归一化必须一直在路上；真 fixture 只有 #3 一次快照，别拿它当「远端不会变」的证据。无跨进程 e2e（用假上游 `ThreadingHTTPServer`，真远端升级只能靠 fixture 复检） |
| 门禁 | `verify_patch.py` ✅ + `build.sh` ✅ + `ctl.py doctor` ✅（只读体检，`exit 0`） + `ctl build/up/launch/down/rollback` ✅（写操作，§8.6 五条断言，`build --deploy` / `launch` 已真跑） | 11 处锚点 × 多目标漂移判定、chunk 改名、运行时 shim 漂移、基线 diff、一条命令重放并复检、补丁副本动态发现与「产物≠在跑的副本」判定、running 任务闸门 | 冒烟已真跑通过（下格），判定已落成 `ctl smoke` 断言（见下 2）——但**触发也已脚本化**（`ctl generate`，见下 4）：`ctl smoke` 自己仍不驱动 GUI |
| 生成 | 真 app 手工 ✅ + 2026-12-28 起经 `ctl build --deploy` → `ctl launch` → 真点 GUI 的**新部署体冒烟** ✅ | t2v / i2v / r2v / flf2v 各 ×1 succeeded + delivered（§4）；新 shim（sha 与工作区一致）下 attempt **#16** `succeeded`/`published`/`deliveredAtMs` 非空，事件链 `start(host_spawned)→bootstrap→nodes.fetched→attestation.built→attestation.sent(fd3)→prompt.submitted→history.normalized(dropped [id,metadata])→output.backfilled→heartbeat(backfilled:1)`，产物 0600 / `nlink==1` / 命名空间目录内唯一 / 文件名 `video_00001_.mp4` 合规，同字节成片回流到项目 `resources/视频_7.mp4`；`explain` 无 ERR（exit 0）、`doctor` 无 ERR（exit 0）、无 `h3-observation-failed`；**N1 后首跑 attempt #19**（内置三实例 + `policy=vram_free`，不再固定 `:8000`）：`route.selected{reason:"ws"}` 按 `[空闲, 显存]` 选 `:8000`（22847 MiB vs 1088/1252），`ws.routed → prompt.submitted → 每次 /history 轮询` 全程同实例，smoke 0 提醒；**attempt #20 实测**：`ctl generate` 提交 18:32:17 → `route.selected{reason:"ws"}` → `:8000`，终态 `succeeded/published/delivered=True`，产物 `4c49102f-…/video_00001_.mp4` 8,487,929 B（`0600`/nlink=1/目录内唯一/sha `50c5877a` == 事件），成片回流 `视频_11.mp4`；同一 shim 进程连做两次（#19/#20），心跳 `backfilled` 峰值升到 2；**#21 = sidecar 钉死 `:8001` + `policy=fixed`**（不探测）在只剩 1.06 GB free 的卡上真跑：`generation=3`、产物 4,011,519 B / sha `ec2db13f`、回流 `视频_12.mp4`、smoke 0 提醒 → 钉死一台这条配置路径与「显存吃紧」都不是阻断项（§11.2） | 无 full 档位、无 Turbo 关闭；**多 attempt 并行在画布路径上做不到**（attempt 在飞时「发送」变「处理中」，见 §11.2） |
| 生成的触发 | `ctl generate`（AppleScript 走辅助功能）✅ 实测 2026-12-28 | 枚举画布窗口 → 描述含「输入 @ 引用节点」的输入框 + 右下「发送」几何配对 → 聚焦 → **剪贴板粘贴**提示词 → `key code 36`（Return）；闸：提示词含 `GENERATE_TOKEN`、无 running 任务、有在跑的补丁副本、class+坐标二次校验、粘贴后读回、贴完「发送」必须由灰变亮；提交后按台账 `ordinal` 认新 attempt 并追到终态 | 只读 GUI 的可见状态，不判产物内容（那是 smoke）；没给辅助功能授权就整条不可用；节点参数（i2v/r2v/flf2v 的参考素材）仍靠画布已有状态 |
| 通路 2 | 真 app 手工 ✅ | `run_workflow`→`watch_job`→`fetch_outputs` ×3 completed；`search_models` 经 8188 | 无脚本化；`models` 族缺席 `proxy.py` 时的失败形态未固化 |
| Design L1/L2 只读 | `test_design_proxy.py` ✅ 10 项 + 官方脚本实测 + 真 app/gateway 验证 | 安装态哈希/幂等/漂移拒绝/安全清理、argv 改写（含 `/api/system_stats`）、client/prompt/file 亲和、CORS/PNA、跨站头剥离、HTTP/WS 假上游往返；28 变体版本表（15 视频 + 12 图片 + 1 音频）、H3 loader 替换与媒体图原样安装、双哈希/幂等/拒绝覆盖/只删自有映射；26 个唯一依赖的预检 safetensors marker、幂等与只删自有文件；Design 4.0.24 画布与已有素材预览正常；28 个模板经 `status-all` 复检均为 `mapped/graphMatches/installed/selectable=true`、`readiness=ready`，桌面依赖缺失为空 | 26 个依赖的本地 marker 只用于桌面预检，实际采样已由一次 T2V internal direct run 证明；fal LoRA 已部署且被三台远端与桌面检查识别，但三种 LoRA 图尚未真跑；画布卡片 `/run` 的 ack 断链仍在，但 direct run 的 `/prompt`、远端 success、`/view`、MP4 物化和 v3 视频节点回流均已验证；I2V/R2V/LoRA 与多 client `/queue` 聚合、混合素材仍未验证；新增图片/音频只完成结构、映射和远端权重核对，尚未真实采样，且 6 个 BF16 变体仍缺远端权重 |

**仍要补的测试**：
1. ~~`test_multi_upstream_routing.py`~~ ✅ 21 项（2026-12-28，随 §11.1 落地；后两项属 §11.2、末三项属 §11.1.8）：三个假上游
   （`/queue`、`/system_stats.devices[0].vram_free`、各自独立的 `history`/`view`/`uploads` 集合），
   在进程内起真 `shim.Handler`。断言：集群形态不把主选挪位；`/prompt` 先比空闲再比显存
   （最松但正在排队的 A 必输）；`client_id` 绑定赢过策略（显存变了也不换实例）；`/ws?clientId=` 绑实例后
   会话内 `GET /history`、`/view` 同实例；history 轮询全程回到跑的实例；**杀掉 Handler 重启后仍走原实例
   且不回显存最高的那台**；亲和被剪后并发探测三实例找回（`history.route_recovered`）；
   产物只在一台上时先撞错再轮询补到（`view.route_recovered`）；回写从**跑图那台**取字节（不是主选那台）；
   `/upload` fan-out 三台都收到且响应是归一化后的 `image/upload/*`；撞名改名那台被剔出候选（否则上游 400）；
   `policy=fixed` 一台不探、钉死主选；不可达实例被跳过；2 s 探测缓存让连续轮询只探一次（无 `queue.probe` 事件）；
   多实例下 `/system_stats` 仍只改 4 个字段且 `devices` 是真数字；裸 `/history` 聚合三台并按 id 绑定。
   §11.2 的两条：两个 attempt 同时在飞（各自 `prompt_id`/亲和/命名空间互不串，产物字节各归各卡）；
   同一 attempt 八个 handler 并发轮询 `/history`（命名空间里只有 1 份成品、`/view` 取件 ≤2、
   没有 `.h3-artifact-*` 残留）。
   §11.1.8 的三条：同签名换 attempt / 换命名空间 / 换提示词仍回热卡（另一台显存更多也不换），且 `/ws`（先于 `/prompt`）
   也按 `last_sig` 认签名；热卡 `pending=5` 时逃生阀生效、让位给空闲卡；`workflow_signature` 忽略文本/seed/命名空间
   但**认节点类型与模型名**（`unet_name` 一变就是另一批权重 → 签名必须变）。
   假上游**故意**在 history 里多塞 `id`/`metadata` —— 路由与 §3.6 归一化必须共存。
   隔离要点：`H3_LOG_DIR`、`H3_ROUTE_FILE`（亲和表绝不能写进受管 `local-h3/`）、`OUTPUTS_DIR`、
   `H3_DEBUG_DIR=None`（契约 fixture `/tmp/h3_probe/` 不可被测试覆盖）。
2. ~~真 app 冒烟脚本~~ ✅ `ctl smoke --since 4h [--attempt N] [--json]`（只读）把「点完 GUI 之后该看到什么」
   落成断言：契约事件链齐全（`start → bootstrap → nodes.fetched → attestation.built → attestation.sent →
   prompt.submitted → history.normalized → output.backfilled`）、链与 attempt 同窗、`prompt_id` 存在、
   shim 侧失败码缺席（`prompt.rejected`/`attestation.fd3_failed`/`output.backfill_error`/`output.fetch_failed`/
   `object_info.failed`/`upstream.*` + 任何 `lvl=error`）、主进程侧失败码缺席（`h3-observation-failed`/
   `h3-task-runtime-crashed`/`runtime-start-timeout`/`generation-failed`/`runtime-crashed`）、台账终态
   （phase / terminalReason / deliveredAtMs / runtimeGeneration / namespace）、产物不变量（0600、nlink==1、
   命名空间目录内恰好 1 个文件、size 与 sha256 前 8 位 == `output.backfilled` 事件、目录名 == 台账 namespace）、
   心跳 `backfilled>=1`、成片以**同 sha256** 回流到 `LibTV Data/cache/LibTVCache/accounts/*/projects/*/resources`。
   只认 `host_spawned` 为真的那次 `start` 所属 pid，孤儿 shim 事件剔除并报 INFO（§3.1 约定）。
   取样口径（踩过一次才知道必要）：托管环境的 shim 进程**早于** attempt 存在、且一个 pid 会服务多次生成，
   所以 `--since` 只框台账；链的判定按 attempt 取 —— 五环（start/bootstrap/nodes.fetched/attestation.*）
   取「本次提交之前最近的一次」，三环（prompt.submitted/history.normalized/output.backfilled）取「attempt 跨度内」，
   顺序断言只在这组样本上做，否则上一次生成的 `output.backfilled` 会把本次的 `history.normalized` 判成乱序。
   实测：attempt #17（16:37 GUI 提交、16:39:58 交付，`prompt_id=8ea3c936…`，产物 4,654,127 B、sha `bb0d6476`
   == 事件、成片回流 `视频_8.mp4`）全绿 exit 0；attempt #16 同窗复跑 exit 0；
   `--attempt 11 --since 30d`（产物已被 §12#5 清理）→ 5 项 FAIL、exit 1，负例证明它不是橡皮章。
   **它不驱动 GUI**：触发那一步是下面 4 的 `ctl generate`；smoke 只把判定从回忆里拿出来。
4. ~~可重放的生成~~ ✅ `ctl generate [--prompt TEXT] [--appear 180 --wait 600] [--no-wait] [--dry-run] [--json]`
   （`tests/test_generate.py` 11 项）。三段式，**枚举 → 选择 → 提交**：AppleScript 只按 index 递归吐 TSV
   （class / 点分层路径 / x y w h / enabled / description / value），选择规则留在 Python —— 换 LibTV 版本时
   只动这张表，不动脚本；AppleScript 里逐属性发 Apple Event 会把耗时炸到分钟级，每层一次
   `properties of every UI element` 实测 10 s（`entire contents` 要 19–36 s）。
   踩过的四个坑（都在代码里）：
   ① **`set_value` 会把输入框里的 @节点 mention 压成纯文本**（整段替换 contenteditable）→ 用
   `set the clipboard to txt` + `keystroke "v" using {command down}`，走编辑器原生输入路径；
   ② **AX 点「发送」不触发 React 的 onClick**（`AXPress`、`AXPress` 的坐标点击都无 attempt）→ 真人等价路径是
   聚焦输入框 + `key code 36`；③ **枚举时「发送」必然是灰的**（输入框为空），所以选择层只要求它存在，
   启用闸挪到粘贴之后（`ERR send_disabled_after_paste`）——否则真机上 `pick` 永远是空集；
   ④ AppleScript 里 `整数 & ","` 拼出的是 **list** 不是 text，坐标二次闸字符串比较必假（第一次真跑就是这么被自己拦下的）
   → 逐维 `as integer` 比。
   提交与否**不靠 UI 断言**：按台账 `ordinal` 严格大于基线认新 attempt（时间戳会并列），没出现就失败并截输入框区域
   （`/tmp/h3_generate_timeout.png`）。提示词必须含 `本地 H3 视频`，否则可能落云端链路（花积分且不验证通路）。
   真跑闭环（2026-12-28 17:29）：`ctl generate` 默认提示词 → `OK focused=yes pasted=yes send=enabled cleared=yes`
   → attempt **#18** `succeeded / published / delivered`（`prompt_id=d0f19290…`，走 upstream `:8000`）
   → `ctl smoke --attempt 18 --since 30m` 11 项全绿 exit 0（产物 3,399,532 B、`0600`/nlink=1/目录内唯一、
   sha `77a2b582` == 事件、成片回流 `视频_9.mp4`）。`--dry-run` 打印的三条命令就是真正执行的三条。
   第五个坑（N1 那轮才暴露）：**终态判定不能抢在 `deliveredAtMs` 之前**。`succeeded` 落台账后，交付那笔还要
   几秒才写；attempt **#19** 就是这么被 `ctl generate` 自己读成 `delivered=False` 而报 ❌（同一 attempt
   稍后 `ctl smoke` 复跑是「0 项提醒」）。修法：循环里 `succeeded` 且未 delivered 就继续轮询到 `--wait` 结束，
   `gen_outcome` 的超时分支只在 phase 非终态时才认 `timed_out`。同一口径的坑还在 smoke 的
   「心跳 `backfilled` 峰值」——心跳周期 30 s，产物刚回写就判会读到 0（假 WARN），等一个周期再判。
   #20 复跑证明这条修复有效：18:32:17 提交 → 18:36:04 `delivered` → `ctl generate` exit 0，
   `ctl smoke --attempt 20` 0 项提醒。
   第六个坑属 §11.2：attempt 在飞时 composer 同一位置的「发送」变成**「处理中」**，而 `pick_composers`
   （`ctl.py` L1267-1289）要求那个按钮的描述恰为「发送」→ 第二次提交在**发现阶段**就被拒。
   这不是工具失效，是产品没有并发入口；`--allow-parallel` 只松 `assert_no_running` 这一道我方闸，
   其余闸照旧（测试断言它会停在「没有补丁副本」那道，而不是 running 那道）。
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

### 11.1 N1 多实例选路与实例亲和 ✅（2026-12-28 实现 + 真跑）

**问题**：shim 只有单上游，三张卡只用一张；且 ComfyUI 的 `history`/`view`/`queue` 是**实例本地**的，
换实例后取不到产物。

**实现**（`runtime/shim.py`，契约影响：无 —— graph 与 digest 不变）：

1. **配置**：`_apply_upstream_config()` 优先级 = sidecar > 环境变量 > 内置默认
   `DEFAULT_CLUSTER = 10.203.3.52:8000/8001/8002`，`policy=vram_free`（形态见 §8.3）。
   表示法上 `UPSTREAM_HOST/PORT` 恒为**主选**、其余成员进 `EXTRA_UPSTREAMS`，
   所以旧 sidecar、旧测试（直接改这两个全局量）与 `policy=fixed` 的老行为一字不变。
2. **亲和表** `local-h3/shim-routes.json`（0600，`mkstemp` + `os.replace` 原子写）：
   `prompts`(prompt_id→实例) / `clients`(client_id→实例) / `artifacts`(产物坐标→实例) /
   `assets`(素材文件名→**确实持有该名字**的实例集合) / `graphs`(工作流签名→实例，见 8) /
   `backfilled`(已回写命名空间，跨进程，见 §11.2)。
   每表按插入序剪枝（prompts/artifacts 500、clients 64、assets 200、graphs 128）；绑定即落盘，
   启动时 `_load_state()` 回读并丢弃已不在集群里的绑定（表被剪/实例下线都不会指向空处）。
3. **选路时机**：`POST /prompt` 前只读探各实例 `/queue`（`queue_pending+queue_running` 为空 = 空闲）与
   `/system_stats.devices[0].vram_free`，**空闲优先，再比显存**；探测结果缓存 2 s（`PROBE_TTL`），
   免得主进程每 2 s 轮询 `/history` 被放大成三路上游请求。`client_id` 同时绑定，
   `/ws?clientId=…` 先于 `/prompt` 到达，所以 WS 是亲和起点（升级时拿不到 prompt_id，只能靠 clientId）。
   `/prompt` 的候选还要被 `assets` 过滤：图里 `LoadImage/LoadVideo/LoadAudio` 引用的素材必须在那台卡上。
4. **`GET /history/<id>`**：命中直连；未命中（重启过 / 表被剪）并发 `GET /history/<id>` 三实例，
   取首个含该 key 者并落表（`history.route_recovered`）；三台都没有才按选路抛给新实例（让 running 可见）。
   多实例下裸 `GET /history` 改为三路聚合（顺带补 `prompts` 绑定）。
5. **`GET /view`**：产物坐标命中直连；404 则按其余实例轮询补一次并重新绑定（`view.route_recovered`），
   取到即绑到**真正持有该文件**的实例，后续预览不再重复探测。
6. **`/upload/image|video` 改为 fan-out**（未在设计里，但不做则选路必错）：并发上传到每台，
   按响应里的 `name` 记 `assets` 归属 —— ComfyUI 撞名会静默改名（`foo_0001.png`），
   **改名即判「这台没有这张图」**，把这台从候选里剔掉（`upload.name_divergence` WARN）；
   响应只取首个成功者并照旧归一化（§3.8），主进程看不出差别。
7. **`/system_stats`**：只改写 §3.5 那 4 个字段不变；`devices` 取**当前选路最优**那台的真实数字
   （按 `vram_free` 排序试，第一台不可达才回落），`qu()` 的四闸仍全过。
   `/queue` 聚合仍不做（主进程不读，优先级低）。
8. **同流同卡（sticky）**：`vram_free` 排序回答的是「此刻谁闲」，但**同一个工作流回到跑过它的那台才快** ——
   换卡 = 那批权重重新加载（§11.2 里 `vram_free` 低只是权重驻留，这里它反过来变成**反向**信号：热卡显存必然更紧）。
   `workflow_signature(graph)` = `sha256(sorted(class_type) ++ sorted("k=v" 模型名输入))[:16]`，模型名输入取
   `ckpt_name / unet_name / vae_name / clip_name / lora_name / control_net_name / model_name / style_name / embed_name`。
   **故意不含**节点 id、连线、提示词文本、`seed`、`filename_prefix`：画布每次提示词都不同，拿全 graph 哈希就等于
   sticky 永不命中（先写过这一版，是错的）。签名→实例进亲和表新表 `graphs`（剪枝 128），并记 `last_sig`。
   `_pick(soft=find_graph(sig))` 只在**那台可达且 `queued <= STICKY_MAX_QUEUE`(=1)** 时才压过显存排序 ——
   这是逃生阀：权重热只值一次加载，不值一整条队列。探测返回值因此多了 `queued`（`/queue` 的 running+pending），
   `route.selected` 在 soft 命中时带 `reason:"graph"` + `sig` + `queued`。
   **`/ws` 必须一起参与**：`/ws?clientId=` 先于 `/prompt` 到达，而 `/prompt` 把 `find_client(cid)` 当**硬** sticky
   （无条件回那台）—— 若 `/ws` 仍按显存挑，graph sticky 就被吞掉，且进度事件会落到没在跑的那台。所以 `/ws` 用
   `last_sig`（上次提交的签名）走同一条 soft 逻辑。

新增事件（都带 `upstream`，与 §7.1 的事件流约定同一份）：`route.selected`（reason + 各候选的 `[空闲?, 显存 MiB]`；
soft 命中时 `reason:"graph"` 并额外带 `sig`/`queued`）、
`ws.routed`、`history.route_recovered`、`view.route_recovered`、`upload.name_divergence`、
`upstream.unreachable`（WARN）；`start` 带 `cluster/policy/routes`，`heartbeat` 带 `cluster/policy`，
`prompt.submitted`/`prompt.rejected`/`http.request`/`output.backfilled` 带 `upstream`。

**实测**（attempt #19，2026-12-28 18:21 真点画布）：
`start{cluster:[…:8000,…:8001,…:8002], policy:"vram_free"}` →
`route.selected{reason:"ws", candidates:{":8000":[true,22847], ":8001":[true,1088], ":8002":[true,1252]}}`
→ `ws.routed{client:"5b90253c"}` → `prompt.submitted{upstream:":8000"}` → 之后每次 `/history` 轮询
`upstream` 都是 `:8000`（命中直连，未再探测）；`shim-routes.json` 落表
`prompts/clients/artifacts/backfilled` 各 1 条（`assets` 空 = 这次是 t2v，没上传素材）。
`ctl smoke --attempt 19 --since 30m` → 冒烟通过、**0 项提醒**：链 8 环齐全
（`prompt_id=8bfb8ce8…`，`history.normalized` 18:24:09 → `output.backfilled` 18:24:11）、
两侧失败码缺席、`succeeded/published/delivered=True`、产物 `video_00001_.mp4` 3,517,569 B
`0600`/nlink=1/目录内唯一/sha `8d8ac81b` == 事件、成片回流 `视频_10.mp4`、心跳 `backfilled` 峰值 1。
单元侧由 `tests/test_multi_upstream_routing.py` 21 项固化（含 8 的三条：签名忽略文本/seed/命名空间、
热卡优先、`queued` 超阀让位）。

**同流同卡实测**（#22 / #23，2026-12-28 19:54 / 20:11 经 `ctl generate` 真点画布，同一份默认提示词）：
#22 `route.selected{reason:"ws", upstream:":8001", candidates:{":8000":[true,22868], ":8001":[true,22921], ":8002":[true,1197]}}`
→ 按 `[空闲, 显存]` 选到 `:8001`；跑完权重留在 `:8001`（free 从 22.9 GB 掉到 ~1.3 GB，`:8000` 反而 22.3 GB）。
#23 `route.selected{reason:"graph", upstream:":8001", sig:"62c910c96c591421", queued:0}` ——
**同一个工作流没被显存排序挪去 `:8000`，留在热卡上**（旧规则这里必然换卡）。两次终态都
`succeeded/published/delivered=True`：#22 产物 4,400,855 B / sha `dc5b1d10` → `视频_13.mp4`；
#23 产物 4,168,601 B / sha `d241bede` → `视频_14.mp4`。
台账跨度 #22 2m55s、#23 2m50s —— **省了多少判不了**（n=2，远端排队与权重换入换出都在动）；
能判的是「第二次不再需要把权重搬回另一张卡」这个动作确实发生了。

### 11.2 N2 并行多 attempt 🔶（我方侧已并发安全；并发入口被 LibTV 自己串行化）

- ✅ `BACKFILLED` 与亲和表已**跨进程持久化**：都在 `shim-routes.json`（§11.1），
  `generation++` 后 `_load_state()` 回读，不再靠「本地文件存在性」兜底（那条仍保留，双保险）。
- ✅ 回写加 per-命名空间锁：`_backfill_outputs` 的「读远端 → mkstemp → fsync → os.replace」整段
  在 `_guard(target_dir)` 内，锁按命名空间目录分（`ThreadingHTTPServer` 下两个 handler
  并发写同一 `outputs/<ns>/` 会破坏「目录内恰好 1 文件」与 `os.replace` 原子性）。
- **GUI 侧做不到并发（实测 2026-12-28 18:32，attempt #20 在飞时尝试提交第二个）**：画布 Agent 的
  `text area` 还在（AX `…1.3.1.1` @1039,844「输入 @ 引用节点，或指定模型完成任务」），但同一位置的按钮
  从「发送」变成**「处理中」**（`…1.3.7` @1574,920）→ 一个 attempt 在飞时没有第二个提交入口。
  `ctl generate --allow-parallel` 只松我方自己的闸（`assert_no_running`），松不了产品的闸，
  于是在发现阶段就拒：「没找到画布 Agent 输入框（描述含「输入 @ 引用节点」，右下方带「发送」按钮）」。
  **v1.1.21 的画布路径上「两个节点同时生成」不可达，缺口在 LibTV 侧，不在我方。**
- 我方这一侧的并发已固化成测试（`test_multi_upstream_routing.py` 18 项里的两条）：
  `test_two_concurrent_attempts_keep_their_own_instance` —— 两个 attempt 同时在飞时 `prompt_id`、亲和、
  产物坐标互不串，`nsA`/`nsB` 各落一份，且把 B 卡的产物字节改成可分辨值后仍各取各的（证明不是「谁显存大谁兜底」）；
  `test_concurrent_polls_backfill_the_namespace_once` —— 同一个 attempt 八个 handler 并发轮询 `/history`，
  命名空间里只有 1 个文件（`0600`/nlink=1）、`/view` 取件 ≤2 次、`outputs/` 内外都没有 `.h3-artifact-*` 残留。
- **`vram_free` 是软信号，不是可用性判据**。先记下量到的量级：H3 一次约 22 GB —— `:8000` 在
  `route.selected` 时 `vram_free=22847 MiB`，#20 在飞时降到约 0.6 GB，落终态后回到 22.3 GB。
  再看另外两台（19:10–19:11 两次只读采样，25 s 内不变）：`:8001` 只有
  1.06 GB、`:8002` 1.22 GB free，但这两台自己 allocator 只记 `torch_vram_total≈0.06–0.09 GB`，
  `/queue` 两头为空 —— 这两条旁证都指向「不是这两个进程当下正用着」；但 `torch_vram_*` 三台都报 0.05–0.1 GB
  这个量级（连空闲的 `:8000` 也一样），字段可信度有限，别当铁证。剩下的可能：之前跑过模型留下的驻留
  （ComfyUI 的 scheduler 在新 graph 需要时会把缓存权重换出），或同卡上别的进程/容器。
  只读端点分不出是哪种，于是**实测掉了它（attempt #21，19:16）**：写 sidecar 钉死
  `{"host":"10.203.3.52","port":8001}`（`policy=fixed`，不探测）→ `ctl down --shim` 重载 → 主进程重新
  spawn（`generation=3`、pid 95285），`start{upstream:":8001", cluster:[:8001], policy:"fixed"}`，
  而**提交前那张卡只有 1.06 GB free**。结果：19:16:16 `prompt.submitted` → 19:18:52 `history.normalized`
  → 19:18:54 `output.backfilled`（4,011,519 B、sha `ec2db13f`、`upstream=10.203.3.52:8001`）→
  `succeeded / published / delivered=True`、成片回流 `视频_12.mp4`、`smoke --attempt 21` 0 项提醒
  （第一遍跑出 1 项 `backfilled=0` 的 WARN，等过一个 30 s 心跳周期复跑即 0 —— §9 那个坑第三次复现）。
  跑完再探三台：`:8001` free **由 1.06 GB 变成 22.38 GB**（`:8000` 22.31、`:8002` 1.22 不变）
  → 那 22.9 GB 是新任务进来就会被换出的驻留权重，**不是预留**。
  对选路的含义：`vram_free` 只说明「这张卡上次跑过什么」，拿它做硬约束（地板）会把可用卡误剔；
  能用的判据是 `/queue` 的排起数。也因此：显存层面两路并发 H3 现在**是**可行的（`:8000`、`:8001` 都干净），
  挡住并发的只有 GUI 没有第二个提交入口。
- 验收状态：GUI 路径不可达（上一段）；台账/命名空间/亲和/回写这层的并发由上述两条测试固化。
  剩下的未知全在主进程侧：`attemptId` 台账与 `generation` 是单实例语义，LibTV 什么时候会给出并发入口
  （多标签页画布？Design 的 workspace gateway `/run`？）未实测。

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

已做的一半（2026-12-28，接可观测层时顺手修的隐患）：归一化与落盘**已解耦** —— `_normalize_upload`
原先只在 `if H3_DEBUG_DIR:` 分支里被调用，关掉取证就会破坏 §3.8 契约；现在无条件归一化，落盘只是副作用。
访问日志也已被 `http.request` 事件取代（`log_message()` 不再 print）。

### 11.9 N9 契约回归测试补齐 ✅（上线前必须的三项已完成）

§9 缺口 1–3 已补齐（`tests/test_history_contract.py` / `tests/test_backfill_invariants.py` / `tests/test_upload_contract.py`，各 9 项，
直接 import `shim` 的 `_normalize_history` / `_normalize_upload` / `_backfill_outputs`；`tests/` 里用 `sys.path`
引导到 `../runtime`，跑法 `python3 tests/test_x.py`，无需 pytest）。守的是 §3.6/§3.7/§3.8 三条最脆的契约——都是「远端多一个键就把整条链路打挂」的形态。
产物回写用假上游（`ThreadingHTTPServer`）驱动，同时断言「被请求次数」，因此幂等与不重拉也是可证伪的。
剩余：`test_multi_upstream_routing.py`（等 §11.1）、通路 2 冒烟（`ctl smoke` 只覆盖通路 1 的生成链）。

### 11.10 N10 full 档位与 Turbo 关闭 ⚠️/🔶

权重清单已由 `model-license-consent-store` 的 artifact 组坐实（§3.9），不再需要猜：
`edition:"full"` / `turbo:false` 需要远端池另有 BF16 全量权重与不带 turbo LoRA 的组合
（`minimax_h3_fl2va_bf16.safetensors` 66 GB 级）。
设计：用 `prompt.json` + artifact 组名生成「档位 → 权重清单」映射，做一次远端存在性自检
（`comfy-mcp` 的 `search_models`/`check_models` 经 8188 即可枚举），缺哪些再决定是否 scp。
VRAM 24 GB 下 full 是否跑得动属实测问题，不作设计承诺。

⚠️ 顺带修正一处早前误记：Turbo 开关**不会**改变模型文件名（只切 LoRA 挂载与否），
所以「Turbo 关闭 → 模型名变化」的推断不成立；真正的变化是采样步数与是否需要 turbo LoRA 文件。

### 11.11 N11 统一入口与可观测层 🔶

已落：`ctl doctor / status / tail / explain`（只读）+ `ctl build / up / launch / down / rollback`（写操作）
+ shim/proxy 事件流（§7.1）。未落，按依赖顺序：

1. ~~**把新 shim 部署到受管目录**~~ ✅ 2026-12-28 12:46 已部署（当时无 shim 进程、0 running，不需要 pkill；
   旧部署体备份在 `build/python.exe.prev-124637`，不进仓库）。`doctor` 的 `受管 shim DRIFT` 已归零；
   生产事件流已就位：15:05 主进程 spawn 的 shim（pid 40908）把 attempt #16 的整条链写进 `logs/h3-shim.log`（见 §9 生成格）。
2. ~~`ctl build / up / launch / down / rollback`~~ ✅ 已实现（§8.6）：`up` 实测起 proxy（pid 4531，
   事件 `start`+3×`listen` 落 `logs/h3-proxy.log`）、`down` 按 pgrep 精确 kill 并释放 8188/8189/8190；
   `launch --bundle /Applications/LibTV.app` 与 `rollback --purge`（缺确认）均按预期 `exit 1` 拒绝；
   `build --deploy` 会把闸盖在真正被覆盖的那个副本上（显式传 `LIBTV_RUN_BUNDLE`）。
   ✅ 14:04 **真跑**完成：`ctl build --deploy --seed` 从 `/Applications` 重新 seed 出 `/private/tmp/LibTV-P.app`
   （旧 asar 产物与旧 shim 分别备份为 `build/app.asar.patched.from-*` / `build/python.exe.prev-*`），
   随后 `ctl launch --bundle /private/tmp/LibTV-P.app` 起 GUI（pid 7944）。
   顺手修掉 `app_pid()` 的 pgrep 锚 bug：主程序名是 `LibTV Desktop`（带空格），模式加 `$` 永远匹配不上，
   会把成功的 `open` 判成失败；等待窗口也从 25 s 放到 180 s（新拷贝要先过 syspolicyd 评估）。
3. ~~`ctl install-service`~~ ✅ 已实现（`install-service` / `uninstall-service`）并真跑：
   plist = `~/Library/LaunchAgents/com.libtv.h3-proxy.plist`，`RunAtLoad` + `KeepAlive` + `ThrottleInterval 15`，
   `H3_LOG_DIR` 写死在 `EnvironmentVariables` 里（日志不会漂出受管目录）。
   **必须记住的坑**：plist 不能直接指向仓库里的 `runtime/proxy.py` —— `~/Documents` 归 TCC 管，
   launchd 起的后台进程没有「文稿文件夹」授权，实测连续 `Operation not permitted`（`last exit code = 2`、
   `state = spawn scheduled`）。所以装服务时先把 `proxy.py` + `shim.py` 同步到 `local-h3/proxy/`
   （`proxy.py` 会 `import shim`，两个必须同目录），服务跑那份副本；`doctor` 新增
   「常驻 proxy 副本 == 工作区」防漂移，过期就 `install-service --force`。
   真跑证据：先让手工 proxy（pid 42349）让位 → 服务 pid 48333、`[8188,8189,8190]` 全在听；
   `kill 48333` 后 4 s 内 launchd 拉起 pid 48415，三端口 `/system_stats` 200 —— KeepAlive 生效。
   另：`launchctl bootstrap` 在受限上下文里会回 `Bootstrap failed: 5: Input/output error`，
   代码退回 `launchctl load -w` 继续装（已加载过就先 `bootout` 再 bootstrap，否则改 plist 不生效）。
   已修的隐患：`ctl up` 原先用 `nohup … &`，只挡 SIGHUP，进程仍在调用方的进程组里 ——
   AI 的 Shell 工具一收尾就被整组杀掉，症状是「当场三端口在听、几分钟后全空」（复现过两次：pid 4531、42093）。
   现在走 `spawn_detached()`：中间进程 `os.setsid()` 开新会话后再 fork，自己立刻退出，proxy 被 launchd 收养。
   实测 pid 42349 在 75 s 后仍活、8188/8189/8190 的 `/system_stats` 原样透传远端形态
   （`vram_free`/`torch_vram_*` 这类原生键，proxy **不改写** —— 改字段是通路 1 shim 的活，§3.4）。
   LaunchAgent 只是把它变成开机自启，之后通路 2 不再需要这条手工命令；`ctl up` 保留给临时/单条转发场景。
4. ~~`ctl tui`~~ ✅ 已实现，拆成两层共用同一份取数（`screen()` → `render()`）：
   - `ctl snapshot [--src --since --level --events --inspect N --width --json]`：**非 TTY 的一屏纯文本**，
     可管道、可被 AI 直接读；`--inspect N` 把时间线第 N 条的完整事件 JSON 折行展开；
     有 ERR 则 `exit 1`（和 `doctor` 同一语义）。
   - `ctl tui [--refresh 10]`：curses 实时版，同一 `render()`。键：`r` 立即刷新、`f` 切源
     （shim+proxy+main → shim → proxy → main）、`w` 只看 warn/error、`+/-` 时间线条数、
     `1-9` 钻取、`q` 退出；退出码同样按有没有 ERR。屏幕不够高时自动少画几条时间线，**底行判定一定留着**。
   三盏灯 = 补丁副本（三条 check 里最坏的那个：副本在跑 / 产物==运行副本 / 受管 shim 一致）
   + shim 心跳（30 s 周期，超 3 个周期没心跳才 ⚠）+ proxy 心跳（60 s 周期，同规则）。
   心跳永远从 `h3-shim.log`/`h3-proxy.log` 两条流取，**不受 `--src`/`--level` 过滤影响** ——
   否则「只看 main」会把灯变成「没证据」，看着像挂了。一屏要跑 `verify_patch` + 远端只读（≈2 s），
   所以 `--refresh` 默认 10 s，别按 2 s 刷。
5. ~~冒烟断言~~ ✅ 2026-12-28 15:05–15:08 真跑：新部署体下真点 GUI 发出一条 t2v，attempt #16
   `succeeded`/`published`/`deliveredAtMs` 非空，产物不变量全过，`explain` 与 `doctor` 均 `exit 0`（无 ERR）。
   判定已脚本化：`ctl smoke`（§9「仍要补的测试」2）复核同一次真跑的证据，`--attempt 11 --since 30d` 这类负例会 FAIL。
   可重放的生成也已落地（`ctl generate`，§9 4）：辅助功能定位画布输入框 → 粘贴 → Return，之后按台账
   `ordinal` 追 attempt 到终态，判定仍是 `ctl smoke --attempt N`。

---

## 12. 未决问题（需要拍板）

| # | 问题 | 现状 | 建议 |
| --- | --- | --- | --- |
| 1 | 是否把通路 2（`proxy.py` + background 键）纳入同一启动器 | ✅ 已定：统一入口 `ctl.py`（CLI 内核 + TUI 薄壳），`proxy.py` 用 LaunchAgent 常驻；通路 1 的 shim 仍由 LibTV 自己 spawn，启动器只体检不代管 | 只读层与写操作（`build/up/launch/down/rollback`）已落地（§8.6），展示层 `ctl snapshot` / `ctl tui` 已落地（§11.11 4），常驻服务 `ctl install-service` / `uninstall-service` 已落地并真跑（§11.11 3）——**这一条已收口**，剩下的只有「冒烟可重放」（§9） |
| 2 | `launch_comfyui`/`stop_comfyui` 这两个 MCP 工具会不会在 Mac 本机误起真 ComfyUI | 已确认 `stop` 打到 pid=1 无害；`launch` 应避免 | agent 侧提示词禁用，或 comfy-mcp 补丁隐藏这两个工具 |
| 3 | 通路 2 的载荷是否需要本地固化 | 两源现取现用（画布导出 UI 件 / comfy 模板库，§2.4），已无本地链路库 | 要「已在远端跑通」的可复现链时，用 `fetch_template` + `set_workflow_slot` 现场生成；不维护本地 workflow 库 |
| 4 | LibTV 云 API（tts/人声分离/云端擦除）是否代理 | 未调研 | 另立一条线，不并入本架构 |
| 5 | 受管 `outputs/` 的历史产物清理策略 | 2026-12-28 16:1x 手工清过一次：14 个命名空间 → 5 个，37 MB → 11 MB。删的判据 = 台账 `phase=succeeded` 且 `terminalReason=published` 且**不属于最新 3 个**（共 9 个 / 25.9 MB）；`interrupted` 那 2 个留着当中断证据。删前核对过项目侧副本同 md5（`视频_7.mp4` == `outputs/b4c3dea4…/video_00001_.mp4`），台账一律不删 | 策略仍没固化：要么做成 `ctl prune-outputs`（同一判据 + `--keep N`），要么就这么手动清（磁盘不紧张时不值得做） |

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
├── AGENTS.md  给 AI 的工作规则（硬规则 / 契约红线 / 门禁 / 已知坑，指向本文不重复推导）
├── ctl.py     统一入口：doctor/status/tail/explain（只读）+ build/up/launch/down/rollback（写操作，见 §8.6）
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
| `ctl.py` | 统一入口（CLI 内核；TUI 以后只是它的薄壳） | ⚠️ `doctor`/`status`/`tail`/`explain`（只读）+ `build`/`up`/`launch`/`down`/`rollback`（写操作，§8.6 五条断言）已实现；`up`/`down` 实测起停，`build`/`launch` 未真跑（需授权）；`install-service`/`tui` 未实现 |
| `runtime/shim.py` | 运行时替身（反代 + 协议 + 回写）+ 事件流格式定义（单文件约束，见 §7.1） | ✅ 已部署到受管 `python.exe`（12-28 12:46，旧部署体存 `build/python.exe.prev-124637`）：`verify_patch` 判 `PATCHED-EXACT`、`doctor` 的 `受管 shim DRIFT` 归零；⚠️ 生产事件流要等下一次真生成（主进程 spawn）才有内容 |
| `runtime/proxy.py` | 通路 2 `models` 族的必经转发器（硬编码 8188） | ✅ 已验证（`search_models` 最高频，6 次调用）；已接事件流 `h3-proxy.log`；⚠️ 当前未运行 |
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
