# LibTV Local Proxy 设计文档

> 日期：2026-12-28（2026-12-31 文档治理） · 状态：已实现链路的 as-built 规格 + 下一阶段演进设计
> 前置阅读：`LibTV-RESEARCH.md`（调研与逆向过程记录，本文不重复推导过程，只给结论、契约和取舍）
> 适用版本：LibTV 1.1.23-1364（`com.liblib.libtvdesktop`；主进程锚点识别集兼容 1.1.23 / 1.1.22 / 1.1.21）/ 远端 ComfyUI 0.49.3 × 3（同一批实例的两条物理链路入口 `10.203.3.52:8000-8002` 与 `121.17.49.99:8000-8002`，按实例可达性自动回退）

---

## 0. 文档定位

| 章节性质 | 标记 | 含义 |
| --- | --- | --- |
| 已验证 | ✅ | 真 app 或 `test_guardian.py` 实测通过，可直接照此复现 |
| 已实现未压测 | ⚠️ | 代码在链路里，但只在单实例/串行场景下跑过 |
| 设计待定 | 🔶 | 本文给出的目标设计，尚未实现，实现前需复核契约影响 |

**§11 的标记另有一层含义：完成度**（不只是验证度）——✅ = 已收口，别再翻旧账；⚠️ = 已落地但受外部限制
（LibTV 行为、产品无入口）；🔶 = 还能做。看 §11 时先看标记再看正文，别把已收口的条目当成待办。

**本文只放契约、判据、结论与当前约束**；逐次真跑的 attempt、sha、请求号、时间跨度和排障过程只写
`LibTV-RESEARCH.md` §7，本文用指针引用。测试覆盖写「测什么」，不手写会过期的用例总数；
当前数量以 `for t in tests/test_*.py` 的实际输出为准。

**通路模型（12-28 定稿，与 `LibTV-RESEARCH.md` 一致）**：整个方案只有两条接入通路 ——
① 本机 H3 托管（asar 补丁 + `shim.py` 反代）；② comfy-mcp 插件把远端当本机（comfy-cli `background` 键 + `proxy.py`）。
生成模式已实测 **t2v / i2v / r2v / flf2v 四路全绿**（`LibTV-RESEARCH.md` §4.7），本文 §4、§11.3 已按此更新。
**第三条线 MiniMax Design 不属于这两条通路**（不碰 asar、不做 guardian、另有状态根），规格见 `MINIMAX-DESIGN.md`；
它与本文的唯一交点是共用那三张 4090（§11.1）。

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
| 让「假 ComfyUI」通过 UI 的**本机模型开关**而不打补丁 | 已证伪：平台闸 + GPU 闸硬编码在 JS 里，无环境变量后门（`LibTV-RESEARCH.md` §4.6 方案 A ❌） |
| 双机高可用 / 多用户 | 单机单人场景 |

### 1.3 验收判据（可自动判定）

- `test_guardian.py` 全绿（协议层回归基线）。
- 模型管理页托管环境开关 → 日志依次出现 `startRequested → spawned → ready`。
- 画布「本地 H3」生成 → `phase:"succeeded"` + `delivery:"delivered"` +
  `h3-runtime-memory-released {phase:"succeeded"}`；无导致 `h3-observation-abandoned` 的持续观测失败。
  已知例外：收尾单次 `h3-observation-failed{failures:1}` 可能只是 `/history` 回写超过主进程观测超时。
  `ctl smoke` 仅在 attemptId 精确匹配、无 `h3-observation-abandoned` 且最终 succeeded/delivered 时降为 WARN；
  重复失败、`failures>1`、未交付或其他失败码仍判 ERR（见 §7、§9）。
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
  实测台账：3 条 job 记录 `where:"local"` `host:"10.203.3.52"` 全 `completed`（`LibTV-RESEARCH.md` §2）。
  产物落点是**项目 `comfy_out/<jobId>_NNN.<ext>`**，与通路 1 的 `resources/` 不是同一处（两条线的产物目录不同）。
- **`proxy.py` 不是兜底，是通路 2 的必经件**：`models` 族硬编码 8188；实测 `search_models`
  是最高频 comfy 工具（6 次调用）。`--multi` 映射 8188/8189/8190 → 8000/8001/8002，纯 TCP，HTTP+WS 通吃。
- 两条通路互不依赖（shim 停 → 画布本机 H3 不可用；`proxy.py` 停 → 只影响 models 族），
  但**共用同一批 4090 与权重池** → 并发时互相抢卡，统一选路见 §11.1。
  三条线（含 `MINIMAX-DESIGN.md` 的 Design）放在一起的总览图见 `docs/libtv-technical-architecture.svg`
  （源数据 `.archify/architecture-libtv-technical-20261228-232315/candidate.json`；改结构或入口时两处同步）。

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
├── shim-upstream.json                # 可选 sidecar：存在时覆盖内置三实例默认（形态见 §8.3）
├── shim-nodes.json                   # ✅ /object_info 节点名缓存（集群指纹 + fetched_at，0600）
└── shim-routes.json                  # ✅ 亲和表（prompts / clients / artifacts / assets / graphs / backfilled），0600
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
（`search_models` 经 8188，或直接读 loader 的可选文件名），再提交。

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
- `nodes` 必须按 UTF-8 字节严格升序（`pf()`），且 ⊇ 28 个 `requiredNodes`
  （含 `MiniMaxH3ImageToVideo` / `MiniMaxH3ReferenceToVideo` / `ComfySwitchNode` / `ResolutionSelector` / `VAEDecodeAudio`）。
  实测做法：直接取远端 `/object_info` 的 1403 个节点名排序。
- `model_paths_sha256` 填 `"0"×64`，靠补丁 #8 取消比对；`fork_id="comfy-v0.36.0-libtv-h3-v1"`、`upstream_version="0.36.0"`。
- 代价：首次拉 `/object_info` 是 spawn→ready 的主要耗时（实测 25.7 s）；已有同集群新鲜缓存时跳过，见 §11.6。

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
5. ✅ 下载按 1 MiB 分块写临时文件，`fsync` 且完整校验后才能 replace；截断/断连不得留下半成品或写入 `BACKFILLED`（§11.5）。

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
| `h3-full-frame-model`（66,280,487,368 B） | `minimax_h3_fl2va_bf16.safetensors` | full 档的 t2v / i2v / flf2v |
| `h3-full-reference-model`（66,280,487,368 B） | `minimax_h3_ref2va_bf16.safetensors` | full 档的 r2v |
| `h3-full-text-encoder`（51,506,295,256 B） | `qwen3vl_32b_minimax_h3_bf16.safetensors` | full 档全部 capability |
| `h3-common-vaes` | `minimax_h3_video_vae_fp16.safetensors` / `minimax_h3_audio_vae_fp32.safetensors` | 全部（**不随档位变**） |
| turbo LoRA | `minimax_h3_fl2v_turbo_8step_v1.0_comfyui_bf16`（t2v=i2v=flf2v） / `minimax_h3_ref2v_turbo_4step_v0.1_comfyui_bf16`（r2v） | Turbo 开 |

选档不是「换文件名的黑话」，而是一段可读出映射的函数（2026-12-29 从 `vendor/app.asar.orig` 提取核实）：
`ae = {lite:{clip,frame,reference}, full:{clip,frame,reference}}`，
`Gs(edition, capability, turbo)` ⇒ `unet = capability==="r2v" ? reference : frame`、`vae` 恒 `h3-common-vaes`、
只有 `turbo` 为真才追加 `lora`。⇒ **档位只换三件模型组，VAE 与 Turbo LoRA 与档位无关**。

⇒ **远端共享模型池必须存在同名文件**：lite 四件 + 两个 VAE + 两个 Turbo LoRA + full 三件已确认全部实装
（2026-12-29 逐台复核 `UNETLoader`/`CLIPLoader`/`VAELoader`/`LoraLoaderModelOnly`，见 §11.10）。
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

实测台账（四种 capability 全绿；细节见 `LibTV-RESEARCH.md` §4.7）：

| generation / attempt | capability | 主节点 | 结果 | 产物 |
| --- | --- | --- | --- | --- |
| 5 | t2v | `MiniMaxH3ImageToVideo`（不填帧） | succeeded / delivered | 3,139,425 B |
| 6 | i2v | `MiniMaxH3ImageToVideo` + `first_frame=["114",0]` | succeeded / delivered | 2,754,888 B → `resources/视频.mp4`，sha256 `a0647561…fa461`（736×1312 / 24fps / 5.17 s） |
| 7 | r2v | `MiniMaxH3ReferenceToVideo` + `ref_images.ref_image_0/1` ← `LoadImage` 137/139 | succeeded / delivered | 3,575,590 B → `resources/视频_1.mp4`，sha256 `74e2729f…f66ee`（124 帧 / 5.167 s），`observation-failed` 0 |
| 8 | flf2v | `MiniMaxH3ImageToVideo` + `first_frame=["114",0]` + `last_frame=["127",0]` | succeeded / delivered | 3,105,565 B → `resources/视频_2.mp4`，sha256 `45cf533f…c2eef0` |

早期 4 个 attempt（ordinal 1 failed `generation-failed`、2/3/4 interrupted 因任务中被 `pkill`）保留作失败样本。

capability 由**画布 Agent 自行判定**，不由 LibTV 决定：1 张图**默认**路由到 i2v，
但指令里显式写「capability 传 r2v」就会用这张图跑 r2v（#31/#32 实证，见 RESEARCH §7）；
2 张图会在 r2v / flf2v 之间自选 → 要跑 flf2v 必须在指令里显式写「模式=首尾帧，capability 传 flf2v，
第一帧=X、最后一帧=Y（按此顺序）」，要跑 r2v 则写「模式=参考生视频 / capability 传 r2v」，
参考给 ≥1 张即可（`≥2` 是旧写法）。
数量约束：`r2v → images>=1`；其余 `videos+audios===0 && images===(t2v?0 : i2v?1 : 2)`。
flf2v 语义已用 PSNR 定量验证：输出末帧 vs 尾帧输入 **28.73 dB**（几乎逐像素一致），
输出首帧 vs 第一帧输入 11.90 dB（横→竖重构图所致），对照对（错配方向）仅 8.5–8.6 dB → 接线方向正确。

---

## 5. 关键决策记录（含否决理由）

### D1 走「托管环境劫持」而不是「假 ComfyUI 骗过 UI」

`LibTV-RESEARCH.md`「本机 H3 门槛与 Guardian 协议逆向」已扫遍 `process.env.*`，**没有 h3/debug 后门**；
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
产物名分两段，**两段都不是我方决定的**：受管目录里的 `video_00001_.mp4` 由 ComfyUI 按 `filename_prefix` +
它自有的 `%05d` 生成（shim 原样落盘、不改名 —— 完成凭证绑的就是这个名字）；项目 `resources/` 里的名字由
**主进程**按画布节点标题生成（`<节点标题>[_N].mp4`，`_N` 是同名冲突计数，与 attempt 序号无关）。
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

**Host 重写契约**：`121.17.49.99` 只认自己的 Host —— 实测 `Host: 127.0.0.1:8188`
被直接 `Connection reset by peer`（`10.203.3.52` 不挑，两口是同一台机器）。裸转发器原样透传
Host 会把这条链路的 8188/8189/8190 全打死，所以 `proxy.py` 对上行首包做一次
`rewrite_request()`：`Host` 换成目标 `host:port`；非 WebSocket 请求补
`Connection: close`（pump 只重写首包，keep-alive 复用的后续请求会带原始 Host 出去）；
WebSocket 升级请求保持长连；下游回包原样透传。测试锁在 `tests/test_proxy.py`。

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
| 权重 | `search_models` / `download_model`（走 8188 → `proxy.py`） |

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
| 10 | G6 verify-installation | `Yn` | 平台闸扩到 `win32\|\|darwin`、arch 扩到 `x64\|\|arm64` |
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
| `h3-observation-failed {failures:1}` **只在收尾时一条**，几秒后 attempt 仍 `succeeded` | **不是契约违规**：观测 = `GET /history/<promptId>`（asar offset 14772420：`withGenerationClient(... request("GET", "/history/"+promptId))` → `is(nt(d,xs), c)`），而「完成的那次轮询」要在响应前把产物从远端拉回落盘（§3.7 / D9）——4 MB 局域网传输超过了主进程给单次观测的超时。主进程按 `failures` 计数、下次成功即归零，只有连续到阈值才 `h3-observation-abandoned` → `generation-failed`。`ctl smoke` 仅在本 attempt 只有这一条、`failures=1`、无 `h3-observation-abandoned` 且最终 succeeded/delivered 时降为 WARN；重复失败、`failures>1`、attemptId 不匹配或未交付仍判 ❌ | attempt #22：观测超时 11:57:13.809Z → shim `output.backfilled` 4,400,855 B + `/history` 200 在 11:57:15.002Z（+1.19 s）；#23：12:14:34.746Z → 12:14:35.370Z（+0.62 s）；异常 `LocalH3RuntimeUnavailableError: H3 受管 Runtime 暂时没有响应`，栈顶在 Timeout 回调 |
| `h3-task-runtime-crashed reason:"runtime-crashed"` | 任务 running 时 `pkill` 掉 shim（部署时机错） | `main.log` |
| `H3_INTERRUPTED` | 上游或本机被打断 | 同上 |
| `H3_TARGET_NOT_LOCAL_NODE` | 重试指向了非本地 H3 节点（agent 选错节点） | 同上 |
| 卡在 `spawned` 不进 `ready` | attestation framing/键序/nodes 升序不合法；或 `close(3)` 缺失 | 事件流里有 `attestation.built` 却没有 `attestation.sent` → 就是这条；traceback 看 `h3-shim.err.log`（§7.1） |
| challenge 后立刻断连 | 响应带 body 或凭证放错位置（必须在 header） | `test_guardian.py` 步骤 3 |
| `generation-failed`（远端） | 远端缺同名权重 / 节点缺失 | `/tmp/h3_probe/prompt.json` 对照远端模型池 |
| 上传后**提交即失败**、无 running 任务 | `/upload/image` 响应顶层键或 `asset` 键集不合法（原生多带 `asset.preview_url`） | `/tmp/h3_probe/upload_raw.json` vs `upload.json` |
| 产物在受管目录但画布无资产 | `delivery` 未跑（nlink/权限/多文件破坏 `ic()`） | `ls -l@ outputs/<ns>/` |
| `h3-runtime-vram-headroom-skipped {reason:"missing", vramTotalsMib:null}` 每次 runtime 启动一条 WARN | **不是故障，macOS 上必然出现**：这条来自启动前的「显存余量」优化（给 `prepareLaunch` 传 headroom GiB），数据源是主进程对**本机**的 NVIDIA 探测，跟 shim 的 `/system_stats` 改写无关。asar 里 `readVramTotalsMib:()=>r.hostProbe.vramTotalsMib()`，而 `vramTotalsMib:()=>r.kind==="measured"?r.vramMibByCard:void 0`；探测只在 `platform==="win32"` 触发（`forceReprobe` 与 `l()` 都以 win32 为前提），Mac 上永远停在未测 → `void 0` → `reason:"missing"`。跳过只是不传那个 GiB，启动照常（`verifyAccelerator` 只等 `hostProbe.ready()`） | asar offset 14906796 / 10269039；`main*.log` 里该 msg 与 `h3-runtime-vram-headroom-applied` 从不共存 |
| 服务装载后端口仍空：`launchctl print … state = spawn scheduled`、`last exit code = 2`，`logs/proxy.err.log` 刷 `can't open file '…/runtime/proxy.py': [Errno 1] Operation not permitted` | plist 把服务指向仓库路径，而 `~/Documents` 归 TCC 管 —— launchd 起的后台进程没有「文稿文件夹」授权，KeepAlive 于是变成每 15 s 一次的失败重试 | `install-service` 现在把 `proxy.py`+`shim.py` 同步到 `local-h3/proxy/` 再跑（§11.11） |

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
| `heartbeat`（30 s） | 没有心跳就分不清「空闲」与「死了」；`data` 带累计计数与最近 promptId，另带远端进度 `remote_value/remote_max/remote_at/remote_node/queue_remaining`（§8.6.1） |
| `remote.progress` / `remote.executing` / `remote.status` / `remote.error` | **③ 段（远端执行）唯一的活性证据**：shim 顺路读 ComfyUI 在 `/ws` 上推的 `progress`/`executing`/`status`/`execution_error` 帧，≥2 s 节流、单次 attempt ≤120 条；`data.via` 说明是从主进程隧道里看到的还是探针看到的 |
| `ws.probe_open` / `ws.probe_closed` / `ws.probe_skipped` | 提交后 shim 自己向**跑这张图的那台**开的只读 `/ws` 探针（LibTV 的 `/ws` 十几秒就关，之后没人推帧）；`closed` 带收线原因 `prompt_done/max_life/idle/no_101/…`、帧数与字节 |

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
打包后立刻用 `verify_patch.py --asar` 复检，逐锚点必须全是 `PATCHED`；最后跑 `tests/test_*.py` 全部测试，任一失败即停。

流水线实测跑通（2026-12-28），并暴露两个只有跑一遍才会撞到的坑：

1. **`extract` 需要同名 `.unpacked` 兄弟**：LibTV 的 asar 把 `main/sentry-native-stacktrace.node`（108 KB）
   按 unpacked 约定放在 asar 外，`asar extract` 会去读 `app.asar.orig.unpacked/` → 缺目录/符号链接就 `ENOENT` 中止。
2. **`pack` 必须带 `--unpack "**/*.node"`**：否则原生模块被塞进 asar 内（产物大 108 KB，且 `.node`
   不能从 asar 里 `dlopen`，sentry 起不来）。带该参数后产物 41,976,044 B（= 原版 + 21 B）。
3. **产物与运行副本仍有 329 B 差异**：`/tmp/LibTV-P.app` 的 `main/product-window-dependencies-Cp2XRkw1.js`
   里有临时探针 `console.log("[H3DBG] owner=undefined")` / `"[H3DBG] stage=..."`，**不属于 11 处门禁补丁**，
   是一次性调试插桩。`verify_patch.py` 只判锚点，发现不了这类改动——要判「运行副本 == 可复现产物」
   必须比 sha256 或 `diff -rq`（`verify_patch.py` 已把逐目标 sha256 写进基线，`--diff` 可看出来）。
   下次 `--deploy` 会把这段探针冲掉（需要就重新插）。

手工分步（等价）：

```
1) 原版备份：vendor/app.asar.orig（41,952,234 B，1.1.23，gitignore）
2) npx --yes @electron/asar extract vendor/app.asar.orig /tmp/libtv_asar
3) python3 patch/verify_patch.py --dir /tmp/libtv_asar/main --only dir   # 先判漂移
4) python3 patch/patch_asar.py            # 任一锚点 count!=1 立即 FAIL 退出
5) npx --yes @electron/asar pack /tmp/libtv_asar build/app.asar.patched
6) 运行副本动态发现 /private/tmp/LibTV-<字母>.app（别硬编码副本名）
```

⚠️ **当前实况（2027-01-02 校验）**：补丁存在于运行副本 `/private/tmp/LibTV-N.app`（1.1.23-1364，
asar sha256 `53d77426e9e53bca…`）与仓库产物 `build/app.asar.patched`（同 sha）。
`/Applications/LibTV.app` 已由更新器升到 1.1.23，其 asar 是**未打补丁**的原版
（sha256 `f9c70bdd…`，与 `vendor/app.asar.orig` 一致，逐锚点 `PATCHABLE`）；旧 1.1.22 原版
（`c86f466a…`）留档在 `vendor/app.asar.orig.1122.bak`。
从「应用程序」里启动 LibTV = 回到原版 → 托管环境起不来（`runtime-start-timeout`）。
`/tmp` 里的副本也可能被系统清理 → `--seed-bundle` 重建；若官方新版尚未装入 `/Applications`，
可用 `build --orig NEW.asar --seed-from NEW.app` 从已校验的下载产物构建完整新副本。

⚠️ **仓库里不放 bundle**：原先的 `LibTV-patched/LibTV.app`（1.0 GB、且 app.asar 已被挪走 = 装不回去的残破副本）
已于 2026-12-28 删除。bundle 只在 `/tmp/LibTV-<字母>.app` 存在；即便保留，macOS「App 管理」TCC 也会让工作区内
的 `cp`/`touch` 一律 `Operation not permitted`（与沙箱开关无关）——这就是必须用 `/tmp` 副本运行的原因。
补丁会破坏代码签名，Electron 实测仍能跑；自动更新可能覆盖（`app-update.yml`）→ §11.7。

### 8.2 每次改 shim

日常统一入口是 `python3 ctl.py build`：备份旧部署体（`build/python.exe.prev-HHMMSS`）→
写入 shebang + `runtime/shim.py` 全文 → 确认 0 running 后才 pkill → `verify_patch` 复检。
部署形态仍是 `#!/usr/bin/python3` + 单文件全文；版本目录必须动态发现，不要照抄固定的
`h3-managed-v1-*` 路径，也不要绕过 running 任务闸门手工 `cp`/`pkill`。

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
节点缓存 `shim-nodes.json` 可删除以强制下次启动重新拉取；改上游集群后指纹不匹配也会自动回源。
环境变量 `H3_SHIM_UPSTREAM[_PORT]` 只在手工/测试 spawn 里有意义（主进程会清洗环境），
且它 = 钉死单实例；测试还必须设 `H3_ROUTE_FILE` 与 `H3_NODES_FILE`，否则会把假路由/节点缓存写进受管目录。
prompt/history/upload 调试体**默认不落盘**。重抓契约 fixture 时，在同一份 sidecar 顶层加
`"debug_dir": "/tmp/h3_probe"`（删除该键或设为 `null` 即关闭）；它只在 shim 启动时读取，
改后需在 0 running 时重启 shim。开启后 `prompt.json`、`upload[_raw].json` 沿用原名，
history 写为 `history-<prompt_id>.json`（同一 prompt 的轮询仍更新同一文件，不同 prompt 不互相覆盖）。
这些文件含用户提示词，取完证应立即关闭。

同一台宿主机常有**多个可填地址**（`10.203.3.52`、`121.17.49.99`，实测是同一实例：
`/system_stats` 的 `vram_free`/`torch_vram_free` 与 `/object_info` 字节数完全一致）。它们是**同一批 3 个实例的两条物理链路**，
业务上不区分，只是物理链路不同（用户不想依赖 VPN，因为 VPN 客户端断网不能自动重启）。选路的判据不是「ping 通不通」，
而是 **TCP reachability 与 MiB 级响应的吞吐**：小请求（`/system_stats`、`/queue`、`/history` 轮询）两边落在噪声范围内，
而 `/object_info` / `/view` 这类大响应差 2 倍以上 —— 恰好是 attestation 首拉节点表与产物回写两处耗时所在。
数字与采样口径见 `LibTV-RESEARCH.md` §7。

**双链路自动回退**：`local-h3/upstream-profile.json`（`{"version":1,"profile":"lan"|"wan"}`，0600）
只表示**偏好链路**，不是业务模式。`shim.resolve_cluster()` 逐实例端口在两条入口中挑当前可达的 `(host, port)`：
5 s `LINK_TTL` 缓存 + `chosen` 滞回防抖，显式改偏好时清滞回；两条链路全断才回落偏好入口，让上层照常报
unreachable，不悄悄换实例。`_apply_upstream_config()` 只在「没有 sidecar 也没有环境变量」的生产形态打开
`AUTO_LINK`，使 `cluster()` 动态调用 `resolve_cluster()`；sidecar / `H3_SHIM_UPSTREAM*` / 测试直改全局量保持静态。
proxy `--multi` 每建连按实例端口重解析（8188/8189/8190 ↔ 8000/8001/8002），VPN 断连/恢复都不必重启；
Design 反代只在启动时解析，保护 01-02 已验收的 Router 亲和（`_load()` 在 upstreams 变化时放弃旧亲和）。

改偏好仍是**一个动作覆盖三条线**：`python3 ctl.py upstream set lan|wan`（`--dry-run` 先看计划）与 TUI 里按 `u`
共用 `upstream_switch()`。闸门：目标链路的 8000/8001/8002 全不通 → 拒绝；台账有 running → 拒绝；
存在 `shim-upstream.json`（sidecar 钉死）→ 拒绝，因为档案切不动通路 1、自动回退也只在不钉死形态生效。
切偏好会重启三条线，并把 comfy-cli 的 `background` 指向当前可达实例；`ctl upstream sync-background`
可只改这一项（不重启任何进程）。`expected_background()` 不再钉死可能失联的 8000；`remote_probe` 缓存键由
偏好名改为实际解析出的 `cluster`，链路变化后旧成败立即作废；节点缓存与亲和表按集群指纹失效，不用手工删。

两条推论别弄反：① **ICMP 被过滤 ≠ 服务不可用**，我方 shim/proxy/`ctl` 全走 TCP 上的 HTTP+WS，从不调用 `ping`；
② 两个 IP 都是同一批无认证 ComfyUI 入口，不存在「内网安全 / 公网暴露」的业务区分 —— doctor 不再挂 wan WARN，
也别劝用户切回 lan 或用 VPN。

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
python3 ctl.py up                            # spawn_detached() 常驻 + 按端口确认；前台调试可直接跑下一行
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
| `runtime/proxy.py` | 需要常驻，唯一我方要长期持有的进程 | `ctl install-service`（LaunchAgent）；也可用 `ctl up` 经 `spawn_detached()` 启动 |

补丁不是「打完就完」：自动更新会覆盖 asar，`/tmp` 里的补丁副本会被清理，所以补丁必须当作**可重放的配方**看待，
每次使用前用锚点判定 + sha256 校验，而不是假设它还在。

已实现的**只读**部分：

```
python3 ctl.py doctor [--json]    # 体检，有 ERR 时 exit 1：锚点存活、产物 vs 正在跑的副本、
                                  #   vendor 基线 vs 更新通道、受管 shim vs 工作区、proxy 是否在听、
                                  #   comfy-cli background 键、远端 3 实例健康 + 显存、running 任务计数
python3 ctl.py status  [--json]   # 现场：/tmp 补丁副本及谁在跑、进程、本机端口、最近 attempt、
                                  #   最近 comfy job、日志体积
python3 ctl.py tail    [--json]   # 合流事件流（shim / proxy / 主进程白名单），--since/--level/--follow
python3 ctl.py explain [--json]   # 事件流 × 任务台账 × §7 失效表 → 根因候选 + 证据行（AI 的入口，见 §7.1）
```

`ctl tui` 的刷新语义（别把「周期」当「卡顿」）：一屏 = 日志尾部 + 一次体检。日志每文件最多读 3 MB，
实测 14 个文件 / 35 MB —— 读的量跟「窗口里有几条新事件」完全脱钩，所以按**游标**增量读：
游标 = (inode, 已消费到的字节偏移)，第二次起只读新增字节，解析结果按文件缓存，`--since` 只在缓存出的事件上
现过滤（过滤条件进缓存，换窗口就会读到旧结果的空集）。没换行结尾的最后一行先不解析，等 append 补完再算一次。
实测常规 tick 664 ms → 265 ms、`--since 30m` 的解析 378 ms → 9 ms（第二次起 0 字节）。
轮转换 inode / 文件被换小 / 被删都退回冷读；判据是「游标结果必须与此刻冷读、以及与改动前那套实现逐事件相等」
（`tests/test_ctl_observability.py`）。
取数跑在**后台线程**，主线程只画最近快照，所以体检再慢也不会把界面按停、按键不会排队；底栏自报
「体检 Ns 前 / 数据 Ns 前」，观察工具宁可标明多旧也不把旧数据画成实时的。
`--refresh`（默认 3 s，下限 2 s）只规定「最迟多久重新取一次」。周期里真正花钱的几项各有失效判据 ——
**关键是先把一屏切成冷热两半**，否则刷新间隔与开销成正比（`--refresh 3` 会把冷半屏那 0.6 s 每 3 s 付一次）：

- **冷半屏按 `COLD_TTL`（30 s）复用**：`doctor()` 体检 + `status()` 的现场事实（`verify_patch`、`lsof`×3、
  `pgrep`、`launchctl`、18188 的 `/system_stats`，实测 0.6 s）。**热半屏每 tick 现读**：日志游标增量读 +
  `task_rows()` 台账（实测 0.03–0.07 s）—— 五段视图与「正在生成的任务」吃的就是它，**绝不能进缓存**。
- **锚点判定**按内容指纹缓存（各 asar 的 path+sha、受管 `python_embeded/python.exe` 与工作区 `runtime/shim.py` 的
  mtime），指纹没变就沿用上次判定，`ANCHOR_TTL=300 s` 兜底。它只在 LibTV 升级或我方重部署时才会变，
  犯不着每个周期都 spawn 一次 `verify_patch`（实测 0.6–2.7 s）。
- **远端 `/system_stats`** 失败后按 5→10→20→40→60 s 退避（三台并行、单台超时 4 s；不退避时集群不可达
  = 每个体检周期白付 4 s），退避期间沿用上次失败行，并在体检里写明「(Ns 前的失败，Ms 后重试)」。
  **成功后也有复用窗口**（`REMOTE_TTL=30 s`）：显存与版本变化以分钟计，没有它就是把每个 tick 放大成三路远端请求。
- **缓存旁路**：`--no-cache` 或 `H3_CTL_NO_CACHE=1` 一律绕过（锚点指纹、远端 TTL/退避、体检 TTL、日志游标都不复用）。
  这些缓存只在同进程内复用，测试与门禁默认带旁路 —— 否则同进程里重复跑的 `doctor()` 会互相吃掉结果，
  把真漂移藏起来（缓存唯一能造成的危害就是这个）。
- `r` 键作废体检缓存 + 冷半屏 + 锚点指纹 + 远端 TTL/退避，全部现跑；日志游标**不在作废范围**——它只跳过没变过的字节，
  每次取数都补到文件末尾，不存在「画旧数据」。**`ctl doctor` 这条 CLI 永远现跑**，
  不吃上面任何缓存（§9 的门禁判据必须以它为准）。
- **刷新快于 30 s 心跳不会让 ③ 段更早动**：shim 的心跳是 `HEARTBEAT_INTERVAL`（30 s），③ 段的
  `remote_value/remote_max/remote_node/queue_remaining` 全靠心跳带出；`lastProgressPercent` 在提交后十几秒
  就被 LibTV 自己关掉 `/ws` 而冻结（§8.6.1）。**要更早的进度只能加只读旁路事件，不能让观察层去轮询 `/queue`** ——
  那个响应带整张 prompt 图（MiB 级），而主进程本来就每 ~2 s 轮询 `/history`。

判定仍全部在 `ctl.py` 观察层，不往 `runtime/` 运行体里塞（§7.1）。

### 8.6.1 五段视图：屏幕上要回答的是「现在卡在哪一段」

一次生成 3 分钟起步，95% 的时间落在「提交 → 远端跑完」之间，而这段时间在旧屏上只有「心跳还在」一件事可看。
台账的 `lastProgressPercent` 也指望不上：LibTV 自己的 `/ws` 在提交后十几秒就关掉
（#33 实测 `prompt.submitted` t+4.3s、`ws.closed` t+20.7s、job 跑到 t+196.9s），百分比从那一刻就冻结。
所以主屏按**事件流的段边界**把一次 attempt 切成五段，判据只在 `stage_state()` 算一次 ——
主屏、`d` 明细页、`snapshot --json` 的 `stage` 块读同一结果，不第二处判定。
开发前的原型（五屏等比 mock + 当时的取舍）保留在 `docs/LibTV-TUI-PROTOTYPE.html`：它是 as-designed，
与本节冲突处以本节为准（原型提的「用 `GET /queue` 判排队」已被否掉，理由见下面「远端进度的来源」）。

| 段 | 边界（起点事件 → 终点事件 / 台账字段） | 预算来源 |
| --- | --- | --- |
| ① 托管启动 | 台账 `createdAtMs` → `attestation.sent` / `attestation.built` | 实测 p50 2.2 s / max 3.6 s |
| ② 选路提交 | → `prompt.submitted` | 1.0 / 4.1 s |
| ③ 远端执行 | → `history.normalized` | **同类 cohort 现算** p50/p90/max（减 `SEG_STATIC`） |
| ④ 产物回传 | → `output.backfilled` | 2.8 / 11.0 s |
| ⑤ 交付入库 | → 台账 `deliveredAtMs`（边界事件在 `ctl.py` 里记为 `task.delivered`） | 1.3 / 8.0 s |

- **条形是「已用时 ÷ 该段 p50 预算」，不是完成度**：12 格 = p50 刻度，填满 = 已经花掉一整期预算（`█`），
  超过 p50 整条转 `▓`，再过同类 p90 才转 WARN。别把它读成进度百分比。
- **没有起点就画 `─`，不画 0 秒**：复用已在跑的托管环境时 ① 不存在（窗口里没有 `attestation.*`），
  此时 ② 自动从台账 `createdAt` 起算 —— 那才是这次真花掉的开销。`test_stage_unknown_start_is_a_hole_not_zero` 锁它。
- **③ 的基准是同类，不是常量**：cohort = `edition·capability·turbo`，取同类已交付 attempt 的**全程**
  p50/p90/max 再减静态段实测和（`SEG_STATIC` ≈ 7.3 s）。写死「3 分钟」会在 lite/full、Turbo/standard 之间立刻失真。
- **空闲那一屏给复盘**：没有 running 时显示上一次 attempt 的全程 vs 同类（p50 与 min~max、n）和「慢/大头在哪段」，
  否则「刚跑完 3 分钟，想知道它正不正常」的人只看到三盏灯。
- **③ 段的责任归属是四类互斥话术**：远端在跑（采样/执行帧新鲜，`REMOTE_FRESH=45 s`）→ 远端在排队
  （`queue_remaining>0`，卡的是别人占着这张卡）→ 我方 runtime 失联（shim 心跳 > 3 个周期）→
  只有 LibTV 在轮询（`history_polls` 增速 > 0.2/s，只证明任务没被放弃）。
  ⚠️ `http.request` 是主进程打到 shim 本地 `/history` 的请求，**不能**当远端活性 —— 混进去会把「远端在跑」谎报成实锤。
- **失败码优先于活性**：`SEG_FAIL_CODES`（shim）+ `MAIN_FAIL_CODES`（主进程）命中就一条 ERR，
  远端还在推帧也不降级为「看起来正常」。

远端进度的来源是 shim 的两条**只读旁路**（都不写远端、不进亲和表、不改转写字节）：

1. `Handler._ws_tunnel` 里顺路读主进程 `/ws` 隧道上的帧 → `_ws_note()`：一次 recv 里连多帧时每类只留最后一帧，
   事件按 `REMOTE_PROGRESS_EVERY=2 s` 节流、单次 attempt 最多 `REMOTE_EV_MAX=120` 条，但计数始终写进 `STATS`（随心跳带出）。
   归属判断必须在去重**之前** —— 集群上别人的 job 也会推 `executing:{node:null}`，先按 node 去重会把我们的收线帧吃掉。
2. `_progress_probe()`：`POST /prompt` 成功后对**跑这张图的那台**开一条 `GET /ws?clientId=h3-probe-<pid8>`，
   收线条件 `prompt_done`（`node:null`）/ `max_life` 900 s / `idle` 300 s / 对端关闭；并发上限 `PROBE_MAX=4`，
   握手拿不到 `101` 就一条 warn 收工。LibTV 关掉自己的 `/ws` 之后，③ 段的活性就全靠它。
   这条探针已泛化成共用件（`emit`/`stats`/`prefix`/`via`/`on_frame`/`mine` 参数）：第三条线的
   `design_proxy.probe_generation()` 用它换口 `h3d-probe-*`，默认参数即通路 1 原有行为。

**别为了「看进度」去轮询 `/queue`**：它的响应带整张 prompt 图（MiB 级），而主进程每 ~2 s 已经在打 `/history`；
探测只许读 WS 帧 + 心跳带出的计数（契约红线：探测只读、必须带 TTL，§11.1）。

已实现的**写操作**（均支持 `--dry-run`：打印的就是将要执行的同一条命令；除 `start` 外也支持
`--json` 只输出计划、不执行。`start` 默认进入 TUI，目前没有 `--json`）：

```
python3 ctl.py generate [--prompt TEXT] [--appear 180 --wait 600] [--find-timeout 90 --tab NAME]
                      [--no-wait] [--dry-run] [--allow-parallel] [--json]
                      # 可重放的「点画布」（§9）：辅助功能枚举窗口 → 认画布 Agent 输入框（描述含「输入 @ 引用节点」
                      #   + 右下「发送」几何配对）→ 聚焦 → 剪贴板粘贴 → Return；闸：令牌、无 running 任务、
                      #   有在跑的补丁副本、class+坐标二次校验、粘贴读回、「发送」贴完变亮。
                      #   枚举不到提交对时在 --find-timeout 内再枚举（画布 DOM 要项目页被真指针事件激活才挂进 AX 树；
                      #   --tab 用 CGEvent 点顶部标签页，标签是 React 组件 —— AXPress/AXPick/写 AXSelected 都不切视图）；
                      #   **每轮重试前先查台账**：ordinal 已前进 = 上次提交只是落地慢，再点一次就是同参数白跑一张卡。
                      #   之后按台账 ordinal 追新 attempt 到终态；契约判定仍交给 smoke。会创建真实任务
python3 ctl.py build   [--deploy [--seed]] [--bundle APP] [--no-shim]
                       [--orig ORIG.asar] [--seed-from APP]
                      # = ./patch/build.sh（extract→patch→pack→锚点复检→全部 tests/test_*.py）
                      #   跑完强制 verify_patch 复检产物；产物 sha ≠ 运行副本 → 只提示，必须显式 --deploy
                      #   --deploy 会把选定的运行副本经 LIBTV_RUN_BUNDLE 传给 build.sh（闸与覆盖同一个目标）
                      #   默认顺带部署受管 shim（shebang + runtime/shim.py 全文，先备份旧部署体）
python3 ctl.py up      [--multi | --no-multi --port P --target H:PORT]
                      # 起 proxy.py --multi（通路 2 models 族必经件），spawn_detached() 独立会话 + pid 文件；
                      # 成败一律按 8188/8189/8190 端口判，pid 文件只用于展示；已全听则 no-op
python3 ctl.py launch  [--bundle APP] [--force] [--wait SEC]
                      # 只 open 动态发现的补丁副本；随后按可执行路径确认主进程真的起来了；
                      # --wait SEC 只等 shim（默认 0 = 不等），主进程发现窗口约 180 s
python3 ctl.py start   [--no-proxy | --no-app] [--bundle APP --wait SEC] [--once]
                      [--src SHIM,PROXY,MAIN,DESIGN] [--since 30m] [--level warn] [--events N]
                      [--refresh 3] [--dry-run]
                      # 一键启动并进 TUI：先按端口补通路 2（常驻副本过期则同步 local-h3/proxy/
                      #   并重启服务；已装载但端口不齐则 kickstart；plist 在但未装载则重新 bootstrap；
                      #   否则 ctl up），
                      #   再按锚点补补丁副本（在跑就跳过，多副本共用台账），最后 snapshot/tui；
                      #   幂等、不 pkill shim、不 spawn shim；/Applications 原版在跑时拒绝 start
python3 ctl.py down    [--shim]       # 只停 proxy；已装载服务先 bootout（保留 plist，防 KeepAlive 拉起）；
                                      #   pkill shim 必须显式 --shim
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

首次跑就抓到真问题（以下是当时的历史快照；当前现场用 `ctl status` / `ctl doctor` 查看）：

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
`ctl snapshot` / `ctl tui`（§11.11）与常驻服务 `ctl install-service` / `uninstall-service`（§11.11）已落地：
通路 2 现在由 LaunchAgent 常驻（`RunAtLoad` + `KeepAlive`），重启机器不用再手工 `ctl up`；
服务跑 `local-h3/proxy/` 里的副本 —— 仓库在 `~/Documents` 下，launchd 起的进程读不到（§7）。

### 8.6.2 第三条线的四段视图（`tui` 按 `f`）—— 判据在 `MINIMAX-DESIGN.md`

同一屏在 Design 那一侧只有**四段**（① 会话素材 ② 会话提交 ③ 远端执行 ④ 产物回传），因为 Design 没有 attempt
台账、没有托管启动段、也没有「入库」信号：段边界由 `ctl.design_attempt()` 从 `http.request` 现推，
判据集中在 `ctl.design_stage_state()`（`design_stage_lines` / `design_stage_json` / `snapshot --json` 的
`design_stage` 块同源）。占位词汇与上面五段**同一套**，两屏的条形起点与说明列起点都在第 12/48 格
（`SEG_TAIL` 按显示宽度补，不按字符数）。③ 的终点优先用**远端收线帧**（台账 `generation.finish`），没台账才退回
**第一个 `/view`**；④ 用 `/view` 的 `durationMs` 求和。帧与台账都已落地（`[帧]`/`[账]`）：`design_proxy._ws_tunnel`
复用 `shim._ws_note()` 做只读旁路（转写字节不改、归属 = 我方 `prompt_id`，**不写通路 1 的 `STATS`**），
`<data-dir>/design-generations.jsonl` 的 `submit`/`finish` 行给出 `remote_s` 与工作流签名 `sig`；
同签名满 3 次后 ③ 的预算换成同类实测（`budget_source="cohort"`），否则内置经验。
措辞只说「产物已回传」，不替 Design 宣布交付。
完整判据见 `docs/MINIMAX-DESIGN.md` §2，开发前的原型在 `docs/Design-TUI-PROTOTYPE.html`（原型里的
`[现]/[帧]/[账]` 标注已全部落地，且 `[帧]` 已比原型多一条源：Design 侧也自开了 `h3d-probe-*` 只读探针）。

### 8.7 MiniMax Design —— 已单独立档

Design 是**第三条线**，不属于本节的两条通路：自己的运行体 `runtime/design_proxy.py`、自己的状态根
`~/.hub/plugin-data/comfyui/`、自己的门禁（安装态 `.ready`、`managedBy` marker、桌面依赖预检）。
规格、运维入口、状态快照、判据与缺口全部在 **`MINIMAX-DESIGN.md`**；调研取证与现场调试在
`MINIMAX-DESIGN-RESEARCH.md`（§1 调研 / §2 会话绑定）。与两条通路的唯一交点是**共用同一批 4090**（§11.1）。

---

## 9. 测试策略

| 层 | 现有 | 覆盖 | 缺口 |
| --- | --- | --- | --- |
| 协议 | `test_guardian.py` ✅ | bootstrap / attestation（framing、键序、升序、nodes⊇、HMAC） / challenge 空 body+头凭证 / keep-alive socket 钉定 / `qu()` 四闸 / `POST /prompt` 透传 / WS 101 | — |
| 契约 | `test_history_contract.py` ✅ / `test_upload_contract.py` ✅ / `test_backfill_invariants.py` ✅ / `test_multi_upstream_routing.py` ✅（用例数以运行输出为准） | §3.6 产物项恰好三键、`LoadVideo` 类节点同样裁键、合规响应字节不变、幂等、非 JSON 原样透传、真 `remote_history.json` fixture 复检、`outputs` 节点 id ⊆ `{92}∪LoadVideo`；§3.8 裁 `asset.preview_url`、未知顶层键丢弃、`asset` 残缺整体丢弃、真 `upload_raw.json` 复检；§3.7 0600 + nlink==1 + 命名空间目录唯一 + 临时文件不落 `outputs/` 内 + 已回写不重拉 + 404/截断不留半成品且可重试 + 分块读取/fsync + 并发只拉一次；§11.1 亲和（prompt/client/artifact/assets/graphs 五张表 + 重启回读）、选路（空闲优先再显存、不可达跳过、2 s 探测缓存、`fixed` 不探）、`/upload` fan-out 与撞名剔除、裸 `/history` 聚合、`/system_stats` 仍只改 4 字段；§11.6 节点缓存命中跳过 `/object_info`、过期/损坏刷新、指纹隔离与 stale/required 回退、`/prompt` 连接级失败跨实例改道一次（拿到响应即不重投，全挂收敛 502）；§11.2：两个 attempt 同时在飞互不串、八个 handler 并发轮询只落一份成品；§11.1.8 同流同卡（权重签名口径、`queued<=STICKY_MAX_QUEUE` 逃生阀、`/ws` 也认签名）；§8.6.1 ③ 段的两条只读证据：隧道旁路不改转写字节、一次 recv 连多帧时每类取最后一帧、劈帧与坏字节不抛也不产事件、≥2 s 节流但 `STATS` 计数照常、探针收线原因（`prompt_done`/`no_101`）与并发上限、**探针必须打在跑这张图的那台**（假上游把 `clientId=h3-probe` 单列计数 —— 不分开时「`/ws` 隧道到哪台」的判据会被探针污染成随机值） | **远端升级是持续威胁**：0.49.3 的 `/history` 原生带 `outputs[].id`/`metadata`（本轮 #19/#20 各命中一次 `history.normalized{dropped_keys:[id,metadata]}`），正是主进程 `is()` 会拒的形态 → 归一化必须一直在路上；真 fixture 只有一次快照，别当「远端不会变」的证据。无跨进程 e2e（假上游 `ThreadingHTTPServer`），真远端升级只能靠 fixture 复检 |
| 门禁 | `verify_patch.py` ✅ + `build.sh` ✅ + `ctl.py doctor` ✅（只读体检，`exit 0`） + `ctl build/up/launch/down/rollback` ✅（写操作，§8.6 五条断言，`build --deploy` / `launch` 已真跑） | 11 处锚点 × 多目标漂移判定、chunk 改名、运行时 shim 漂移、基线 diff、一条命令重放并复检、补丁副本动态发现与「产物≠在跑的副本」判定、running 任务闸门 | 冒烟已真跑通过（下格），判定已落成 `ctl smoke` 断言（见下 2）——但**触发也已脚本化**（`ctl generate`，见下 3）：`ctl smoke` 自己仍不驱动 GUI |
| 生成 | 真 app 手工 ✅ + 经 `ctl build --deploy` → `ctl launch` → 真点 GUI 的新部署体冒烟 ✅ | t2v / i2v / r2v / flf2v 各 ×1 `succeeded`+delivered（§4）。**每次真跑的判据**（缺一不可）：事件链九环齐全（`start(host_spawned)→bootstrap→nodes.fetched→attestation.built→attestation.sent(fd3)→prompt.submitted→history.normalized→output.backfilled→heartbeat`）、产物 0600 / `nlink==1` / 命名空间目录内唯一 / `video_00001_.mp4` 合规且 sha 与 `output.backfilled` 一致、成片以同字节回流项目 `resources/`、`explain` 与 `doctor` 均 `exit 0`。最近一次真跑的台账（序号、跨度、产物 sha、回流名）**只登记在 `LibTV-RESEARCH.md` §7**，本行不复制 | **只剩多 attempt 并行在画布路径上做不到**（§11.2）；档位矩阵 lite/full × t2v/i2v/r2v/flf2v × Turbo 已于 2026-12-30 跑齐（§11.10） |
| 生成的触发 | `ctl generate`（AppleScript 走辅助功能）✅ 实测 2026-12-28 | 枚举画布窗口 → 描述含「输入 @ 引用节点」的输入框 + 右下「发送」几何配对 → 聚焦 → **剪贴板粘贴**提示词 → `key code 36`（Return）；闸：提示词含 `GENERATE_TOKEN`、无 running 任务、有在跑的补丁副本、class+坐标二次校验、粘贴后读回、贴完「发送」必须由灰变亮；提交后按台账 `ordinal` 认新 attempt 并追到终态 | 只读 GUI 的可见状态，不判产物内容（那是 smoke）；没给辅助功能授权就整条不可用；节点参数（i2v/r2v/flf2v 的参考素材）仍靠画布已有状态 |
| 通路 2 | 真 app 手工 ✅ + 引擎直跑冒烟 ✅（2027-01-02） | `run_workflow`→`watch_job`→`fetch_outputs` ×3 completed；models 族经 8188 真跑：成功基线 `exit 0` + `envelope ok:true`（`data.url=http://127.0.0.1:8188/models`、43 文件夹）；`proxy.py` 未起时三个子命令真跑（隔离 HOME，见 §11.9）：`list-folders`/`list-folder` → `exit 1` + `envelope ok:false` + `error.code=server_not_running` + `message="failed to fetch http://127.0.0.1:8188/models[/<folder>]: <urlopen error [Errno 61] Connection refused>"` + `hint="check \`--where\` and network connectivity"`；`search` 同码但 `message="models search failed: …"`、`hint="check connectivity / auth"`。MCP 层接住该 envelope 抛 `ComfyCliError(code="server_not_running")`（`_unwrap_envelope`），agent 可见。models 族无 `--host/--port`，无旁路 | — |
| 观察层 | `test_ctl_observability.py` ✅（用例数以运行输出为准） | §8.6 刷新语义：锚点缓存按内容指纹（指纹变必须现跑、`force`/`--no-cache` 旁路、`verify_patch` 错误态**不**写缓存）；日志游标必须与「此刻冷读」及改动前那套实现**逐事件相等**（含无换行结尾的半行不解析、小窗口 seek 边界、窗口恰好等于文件大小时首行要留、`os.replace` 换 inode / 截断 / 删除都退回冷读）；`--since` 窗口 × 三源 × `main` 白名单逐组相等；体检缓存 TTL 命中不重跑、`force` 现跑、返回的列表不与缓存共享对象；远端失败退避 + 成功 TTL（窗口内 0 次调用、`force`/旁路绕过）；冷半屏按 TTL 复用而台账每 tick 现读；一屏每文件只扫一次（无新增 = 0 字节）。§8.6.1 五段视图：已交付 attempt 的逐段跨度与台账一致（⑤ 的边界取 `deliveredAtMs`，全程 = 台账跨度）、同类 cohort 现算 p50/p90（不是写死常量）、③ 段四类互斥话术且**只有本地轮询时不许说「远端在跑」**、失败码优先于活性（两侧都算）、① 没有起点时画空洞而非 0 秒、噪声折叠只折轮询不折证据（`prompt.submitted` / `remote.progress` 必须留下） | `--follow` 是另一套 offset 循环，不经游标；真轮转是 LibTV 自己的编号改名，测试只覆盖 `os.replace` 换 inode；③ 段的「远端到底推不推 `progress` 帧」只在真跑时才能证实（见下缺口） |
| 生成的单测 | `test_generate.py` ✅（用例数以运行输出为准） | `ctl generate` 的提交对配对（几何 + 文本）、`discover_composers()` 的枚举窗口重试与**每轮重试前的台账 `ordinal` 闸**（已前进 → Refused，不再点一次）、慢枚举（`entire contents` 回退）只给前 30 s 预算、`--tab` 标签定位排掉「关闭 X」「新建项目」并走 CGEvent 真点击、剪贴板保存/还原、`--dry-run` 计划与拒绝文案 | 不驱动真 GUI（真按钮链路只在真跑时验证，判定归 `ctl smoke`）；辅助功能授权本身不可测 |

> Design 线（`test_design_proxy.py`）不进这张表：它不是 LibTV 两条通路的测试面，判据与缺口见 `MINIMAX-DESIGN.md` §7。

**三项判定资产**（都已落地，标题原为「仍要补的测试」——现在没有待补的）：
1. ~~`test_multi_upstream_routing.py`~~ ✅（2026-12-28 起随 §11.1 逐步落地；后两项属 §11.2、末三项属 §11.1.8；另含 §11.8 的调试落盘配置与 §11.6 的节点缓存测试）：三个假上游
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
2. ~~真 app 冒烟脚本~~ ✅ `ctl smoke [--since 3h --attempt N --json]`（只读；`--since` 默认 3h，
   `--since 4h` 是真跑后覆盖完整窗口的常用显式传参）把「点完 GUI 之后该看到什么」
   落成断言：契约事件链齐全（`start → bootstrap → nodes.fetched → attestation.built → attestation.sent →
   prompt.submitted → history.normalized → output.backfilled`）、链与 attempt 同窗、`prompt_id` 存在、
   shim 侧失败码缺席（`prompt.rejected`/`attestation.fd3_failed`/`output.backfill_error`/`output.fetch_failed`/
   `object_info.failed`/`upstream.*` + 任何 `lvl=error`）、主进程侧失败码缺席（`h3-observation-failed`/
   `h3-observation-abandoned`/`h3-task-runtime-crashed`/`runtime-start-timeout`/`generation-failed`/`runtime-crashed`；
   唯一一条 `observation-failed{failures:1}` 仅在 attemptId 匹配、无 abandoned 且最终 succeeded/delivered 时降 WARN，
   其他失败码不豁免）、台账终态
   （phase / terminalReason / deliveredAtMs / runtimeGeneration / namespace）、产物不变量（0600、nlink==1、
   命名空间目录内恰好 1 个文件、size 与 sha256 前 8 位 == `output.backfilled` 事件、目录名 == 台账 namespace）、
   心跳 `backfilled>=1`、成片以**同 sha256** 回流到 `LibTV Data/cache/LibTVCache/accounts/*/projects/*/resources`。
   只认 `host_spawned` 为真的那次 `start` 所属 pid，孤儿 shim 事件剔除并报 INFO（§3.1 约定）。
   取样口径（踩过一次才知道必要）：托管环境的 shim 进程**早于** attempt 存在、且一个 pid 会服务多次生成，
   所以 `--since` 只框台账；链的判定按 attempt 取 —— 五环（start/bootstrap/nodes.fetched/attestation.*）
   取「本次提交之前最近的一次」，三环（prompt.submitted/history.normalized/output.backfilled）取「attempt 跨度内」，
   顺序断言只在这组样本上做，否则上一次生成的 `output.backfilled` 会把本次的 `history.normalized` 判成乱序。
   负例：`--attempt 11 --since 30d`（产物已被 §12#2 的手工清理删掉）→ 5 项 FAIL、exit 1，证明它不是橡皮章。
   **它不驱动 GUI**：触发那一步是下面 3 的 `ctl generate`；smoke 只把判定从回忆里拿出来。
   逐次实测结果与产物 sha 见 `LibTV-RESEARCH.md` §7。
3. ~~可重放的生成~~ ✅ `ctl generate [--prompt TEXT] [--appear 180 --wait 600] [--find-timeout 90 --tab NAME]
   [--no-wait] [--dry-run] [--allow-parallel] [--json]`
   （`tests/test_generate.py`，含 smoke 豁免边界与重试闸）。三段式，**枚举 → 选择 → 提交**：AppleScript 只按 index 递归吐 TSV
   （class / 路径 / x y w h / enabled / description / value），选择规则留在 Python —— 换 LibTV 版本时
   只动这张表，不动脚本；AppleScript 里逐属性发 Apple Event 会把耗时炸到分钟级，每层一次
   `properties of every UI element` 实测 10 s（`entire contents` 要 19–36 s）。快速 walk 找不到提交对时，
   自动再用 `entire contents of window 1` 枚举；此时路径为 `e<N>`，submit 仍会重新定位并复核 class/几何。
   一轮两趟都没候选 → 在 `--find-timeout`（默认 90 s）窗口内再枚举：画布那块 DOM 只在**项目标签页被真指针事件激活后**
   才挂进辅助功能树，停在首页时永远枚举不到。`--tab <标签页名>` 时先按名字定位顶部标签元素（`y<260`），
   再用 CoreGraphics `CGEventPost(kCGHIDEventTap, …)` 点它的中心 —— 标签页是 React 组件，
   `AXPress` / `AXPick` / 写 `AXSelected=true` 实测全部「成功」但视图不变；定位时会排掉「关闭 X」「新建项目」
   这类同区控件（点错就是关项目或弹菜单）。
   **重试闸**（#29/#30 的教训，已固化在 `discover_composers()`）：每一轮重试前先读台账，
   只要出现 `ordinal > 基线` 就直接 Refused —— 那说明上一次提交只是落地慢，再枚举再点就是同参数白跑一张卡；
   拒绝信息里给出 `tail --attempt` / `smoke --attempt` 的下一步，而不是让人自己重跑。
   反过来，枚举阶段的 Refused **必然没提交**（`submit` 还没执行、没按 Return），别把两件事混成一条经验。
   整窗回退只在首轮、或窗口剩余 >30 s 时才启动（`composer_probe(allow_fallback=…)`）—— 慢枚举不能把重试窗口撑爆。
   `run_osascript()` 只去行尾换行、不 strip 空白，否则最后一个元素的空 `value` 会丢掉尾 tab 和第 9 列。
   四条实现约束（都已固化在代码里，成因见 `LibTV-RESEARCH.md` §7）：提示词必须走**剪贴板粘贴**而非 `set_value`
   （后者会把输入框里的 @节点 mention 压成纯文本）；提交主路径用 AX `key code 36`，但**合成事件的接受路径随
   LibTV 版本翻转**（≤1.1.22：AX 点「发送」不触发 React `onClick`、只认 Return；1.1.23：AX Return 失灵、
   CGEvent 真指针点击有效）→ submit 的 OK 行报 `sendGeom=x,y,w,h`，`cleared=no` 时 Python 侧按台账确认依次兜底：
   8 s 宽限 → CGEvent 真键盘 Return（`h3_generate_key_return.js`）→ 真指针点发送中心；三步都不落地才 Refused
   并截 `h3_generate_fallback.png` 留证（详见 RESEARCH §7「1.1.23 提交失灵」）；
   「发送」的启用闸必须在**粘贴之后**判（枚举时输入框为空，它必然是灰的）；坐标二次闸要逐维 `as integer` 比。
   若返回 `ERR paste_missing val=`，说明 AX 虽报 focused，React 编辑器仍未拿到原生粘贴焦点；先真实点击一次
   画布输入框再重跑。该分支在 Return 前退出，不会形成第二次提交。
   提交与否**不靠 UI 断言**：按台账 `ordinal` 严格大于基线认新 attempt（时间戳会并列），没出现就失败并截输入框区域
   （`/tmp/h3_generate_timeout.png`）。提示词必须含 `本地 H3 视频`，否则可能落云端链路（花积分且不验证通路）。
   终态判定不能抢在 `deliveredAtMs` 之前：`succeeded` 落台账后交付还要几秒才写（#19 曾被误判 `delivered=False`）。
   规则：`succeeded` 且未 delivered 就继续轮询到 `--wait` 结束，`gen_outcome` 的超时分支只在 phase 非终态时认
   `timed_out`。同源口径还有 smoke 的「心跳 `backfilled` 峰值」——周期 30 s，刚回写就读会得 0。
   并发边界（§11.2）：attempt 在飞时该位置按钮变「处理中」，而 `pick_composers` 要求描述恰为「发送」→ 第二次
   提交在**发现阶段**就被拒；这不是工具失效，是产品没有并发入口。`--allow-parallel` 只松 `assert_no_running` 一道闸。
   `--dry-run` 列出快速枚举、整窗回退、（给了 `--tab` 时）标签页定位 + CGEvent 点击、提交与台账轮询；回退只在快速枚举无候选时执行。逐次真跑记录（判据、产物 sha、跨度）见 `LibTV-RESEARCH.md` §7。

已补齐的三项（§3.6/§3.7/§3.8 三条最脆契约）用 `/tmp/h3_probe/` 的真 fixture 复检；fixture 不存在时自动跳过合成用例仍全跑。

原「这张表里唯一还没做的」通路 2 冒烟 ✅ 已收口（2027-01-02，见 §9 表「通路 2」行与 §11.9：
`proxy.py` 未起时 models 族三个子命令的真跑失败形态已固化；注意 models 族的实际工具是
`search_models`/`download_model`，0.2.0 没有 `check_models`/`install_models` 工具——早期判读笔误）。

---

## 10. 安全与边界

- shim 只绑 `127.0.0.1`，随机端口；`X-LibTV-H3-*` 签名头在转发前剥离，不泄漏 secret 派生物到远端。
- secret 只在内存（`SESSION`），不落日志。
- ✅ prompt/history/upload 调试体**默认不落盘**；只有 sidecar 显式配置 `debug_dir` 才开启。
  开启后会含用户提示词，history 按 `prompt_id` 分文件；取证完毕应删除配置并重启 shim（§8.3、§11.8）。
- 远端 ComfyUI 绑 `0.0.0.0` 且无鉴权，只应在受信任局域网内使用；跨网段需 SSH 隧道（`-L 8188:127.0.0.1:8000`）。
- 本方案仅用于本机个人工作流；不改动 LibTV 云端行为、不绕过积分体系之外的任何限制。

---

## 11. 演进设计（按优先级）

### 11.1 N1 多实例选路与实例亲和 ✅（2026-12-28 实现 + 真跑）

**问题**：shim 只有单上游，三张卡只用一张；且 ComfyUI 的 `history`/`view`/`queue` 是**实例本地**的，
换实例后取不到产物。

**实现**（`runtime/shim.py`，契约影响：无 —— graph 与 digest 不变）：

1. **配置**：`_apply_upstream_config()` 优先级 = sidecar > 环境变量 > 内置默认
   `DEFAULT_CLUSTER = 10.203.3.52:8000/8001/8002`，`policy=vram_free`（形态见 §8.3；
   没有 sidecar 与环境变量时按偏好链路档案取 host，并逐实例解析可达链路（见 §8.3 末段）。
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

**实测**（#19 三实例、#23 同流同卡）：`reason:"ws"` / `reason:"graph"` 选路、后续 `/history` 与
`shim-routes.json` 落表均回到同实例，smoke 无提醒；逐次字段与台账见 RESEARCH §7。
单元测试固化了签名忽略文本/seed/命名空间、热卡优先、`queued` 超阀让位。

**sticky 的收益尚未量化**：#21/#22/#23 跨度为 2m41s / 2m56s / 2m47s，远端排队、权重换入换出与成片大小都在动，
n=3 不足以证明冷热差异。要量化须固定提示词与档位、同时段交替跑冷热；**目前别把 sticky 写成「更快」**。

### 11.2 N2 并行多 attempt ⚠️（我方侧已并发安全；并发入口被 LibTV 自己串行化）

- ✅ `BACKFILLED` 与亲和表已**跨进程持久化**：都在 `shim-routes.json`（§11.1），
  `generation++` 后 `_load_state()` 回读，不再靠「本地文件存在性」兜底（那条仍保留，双保险）。
- ✅ 回写加 per-命名空间锁：`_backfill_outputs` 的「读远端 → mkstemp → fsync → os.replace」整段
  在 `_guard(target_dir)` 内，锁按命名空间目录分（`ThreadingHTTPServer` 下两个 handler
  并发写同一 `outputs/<ns>/` 会破坏「目录内恰好 1 文件」与 `os.replace` 原子性）。
- **GUI 侧做不到并发**（#20 实测）：一个 attempt 在飞时，画布发送按钮变成「处理中」，没有第二个提交入口。
  `ctl generate --allow-parallel` 只松我方 `assert_no_running`，松不了产品的闸；缺口在 LibTV 侧。
- 我方这一侧的并发已固化成测试（`test_multi_upstream_routing.py`）：
  `test_two_concurrent_attempts_keep_their_own_instance` —— 两个 attempt 同时在飞时 `prompt_id`、亲和、
  产物坐标互不串，`nsA`/`nsB` 各落一份，且把 B 卡的产物字节改成可分辨值后仍各取各的（证明不是「谁显存大谁兜底」）；
  `test_concurrent_polls_backfill_the_namespace_once` —— 同一个 attempt 八个 handler 并发轮询 `/history`，
  命名空间里只有 1 个文件（`0600`/nlink=1）、`/view` 取件 ≤2 次、`outputs/` 内外都没有 `.h3-artifact-*` 残留。
- **`vram_free` 是软信号，不是可用性判据，更不能加显存地板**。#21 实测：`:8001` 提交前仅 1.06 GB free，
  钉死该实例后仍成功生成并回流；跑完 free 变为 22.38 GB。那 ~22 GB 是新任务需要时可换出的驻留权重，不是预留。
  `torch_vram_*` 与同卡其他进程的归因不可靠，选路只把 free 当偏好，真正的排队信号看 `/queue` 的排起数。
  因此两路 H3 并发在显存层面可行，当前挡住并发的是 GUI 的单一提交入口。逐次采样见 RESEARCH §7。
- 验收状态：GUI 路径不可达（上一段）；台账/命名空间/亲和/回写这层的并发由上述两条测试固化。
  剩下的未知全在主进程侧：`attemptId` 台账与 `generation` 是单实例语义，LibTV 什么时候会给出并发入口
  （多标签页画布？Design 的 workspace gateway `/run`？）未实测。

### 11.3 N3 四种输入 capability ✅已全部打通

实测矩阵（细节与取证见 `LibTV-RESEARCH.md` §4.7）：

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
3. `ref_videos` / `ref_audios`（`LoadVideo`/`LoadAudio`）已完成实链验证：视频参考及其音轨、
   溢出参考图、独立音频参考均已跑通，过程见 `LibTV-RESEARCH.md` §4.7。
4. 抽帧数量由 `hn()` 定量：`min(⌊(totalFrames-1)/5⌋, images?⌈15/4⌉:0, ⌊15/minClipSec⌋)`。

**遗留**：无 —— full 那一列四格已跑齐（t2v×Turbo #28、t2v×standard #29 与重复采样 #30、
r2v×standard #31、r2v×Turbo 4 步 #32，见 §11.10）。早前记的「r2v 要 ≥2 张参考图挂在目标节点上、
而挂参考没有可重放入口」**不成立**：`r2v` 只需 **1 张**参考，且参考可以是**画布上已有的素材节点**
（让画布 Agent 去接，`ctl generate` 贴一句 `capability 传 r2v` 就够）。真正的约束换成两条：
**档位是节点属性**（lite 节点不能就地跑 full，得新建节点），以及**画布上的参考素材会被移除**（跑前要让 Agent 确认参考还在）。

### 11.4 N4 伪造 `state/runtime.json`（把「补丁恒 ready」升级为自洽状态）🔶 条件触发，暂不做

按 `Kl()` schema 伪造（`LibTV-RESEARCH.md`「画布选本机 H3 模型：选择器逆向」末段）：
`{schemaVersion:2, releaseId:"h3-managed-v1-20260928", archiveSha256:<64hex>, expandedBytes>0,
  forkId:"comfy-v0.36.0-libtv-h3-v1", upstreamVersion:"0.36.0", installedAt:<ISO>, windowsNativeRuntime:<…>}`

收益：可撤掉补丁 #5/#6/#7（补丁面 11 → 8），并让「Turbo 加速档」「H3 能力」等安装态显示自洽。
成本：需同时造 `model-paths.json`/`.comfy-defaults` 与真文件哈希一致（`Me()` 校验 headSha256/tailSha256，
**真权重不在本机时无法完全自洽** → 结论：runtime.json 可伪造，模型哈希校验只能继续靠补丁 #8/#6）。
优先级：中（只在出现「尚未部署」文案时才必要）。

### 11.5 N5 流式产物回写 ✅（2026-12-29 收口）

history 触发的 `_fetch_view()` 不再 `resp.read()` 整份产物：按 1 MiB 分块读取并写入
`outputs/` 之外的 `.h3-artifact-*` 临时文件，同时增量计算 sha256；完成后 `flush + fsync`、
校验 `Content-Length`（有该响应头时）、`chmod 0600`，再 `os.replace` 进命名空间目录。
非 200、空响应、中途断连或长度不符都会删除临时文件且不写 `BACKFILLED`，下一轮 history 可重试；
跨实例轮询、目标文件存在性检查、命名空间锁与产物亲和保持不变。成功事件的 `bytes`/`sha8`
改由流式累计值给出，`ctl smoke` 的核对口径不变。

`_normalize_history()` 仍需完整 JSON（无法流式，可接受）；普通 API 响应也继续完整缓冲，
以便归一化并重算 `Content-Length`，守住 keep-alive 与签名连接语义（§3.3）。直接预览的
`/view` 通用透传尚未改为流式；本次收口的是 history 完成后的**产物回写**内存峰值。

### 11.6 N6 spawn 加速（N6a 已实测收口）与上游韧性 ✅

- ✅ **节点名缓存（N6a）**：25.7 s 的 spawn→ready 几乎全在 `/object_info`（1403 节点）。
  `fetch_nodes()` 现在把排序后的节点名原子写入 `local-h3/shim-nodes.json`（0600），
  元数据含 `version`、`fingerprint`（排序后的集群 `host:port` 集合）与 `fetched_at`，TTL 24 h。
  新鲜且指纹一致时不发 `/object_info`；过期、损坏或换集群后回源，回源成功即修复缓存。
  同集群回源全失败时允许沿用过期缓存（`nodes.cache_stale`），指纹不符则绝不借用其他集群的旧列表；
  无可用缓存才退回 28 个 requiredNodes。`nodes.fetched.source` 区分
  `cache/upstream/stale-cache/required-fallback`。5 项假上游回归在 `test_multi_upstream_routing.py`。
  实测（2026-12-30，同一副本 `LibTV-P.app`、同一项目「试验项目」，三次连续 spawn）：
  - **命中**（#27，shim pid 51536）：`nodes.cache_hit{count:1403, age_s:55774.4, ttl_s:86400}`
    → `nodes.fetched{source:"cache"}`；shim 侧 `start`→`attestation.sent` = **13 ms**，
    主进程侧 `Process Runtime lifecycle spawned → ready` = **0.645 s**。
  - **回源**（#26，shim pid 50171，缓存当时还不存在）：`nodes.fetched{source:"upstream"}`（`/object_info` 2.29 s）；
    `start`→`attestation.sent` = **2.295 s**，`spawned → ready` = **3.016 s**。
  - **反向对照**（#28，shim pid 53424，sidecar 把集群改成单台）：`nodes.cache_invalid{reason:"fingerprint"}`
    → `nodes.fetched{source:"upstream", count:1404}`，`spawned → ready` = **2.589 s**——
    换集群后旧列表绝不借用，指纹判据成立。
  - 缓存不改变凭证：#26/#27 `attestation.built` 均为 31,201 B / 1403 节点（#28 是 31,222 B / 1404，
    远端自己多了一个节点）。
  计时口径 = 主进程 `spawned` → `ready`。省下的只有 `/object_info` 那一趟：这两次它 2.3 s，历史最慢 25.7 s，
  所以「3.0 s → 0.65 s」是这一对的实测差，**不是稳定承诺**，波动来自远端节点表的冷热。
- 上游不可达：`/prompt` 会 502 → LibTV 侧 `generation-failed`。设计：在 shim 内对**未提交成功**的
  `/prompt` 做跨实例重试（配合 N1 亲和表）；一旦远端接受（拿到 prompt_id）就绝不重试，避免重复出片。
  ✅ 已实现（2027-01-02，`_prompt_roundtrip`）：判据按「是否拿到响应」划界——连接级失败
  （OSError / RemoteDisconnected 等 HTTPException：对端没应答，那边根本没建成作业）才换其余实例
  重投一次；远端只要回过响应（含 400 业务拒绝、非 JSON 垃圾）一律原样回传，绝不改道。
  逐实例失败记 `upstream.error{path:"/prompt"}`，改道成功记 `prompt.rerouted{attempt,upstream,status}`（warn）；
  全挂时收敛成 502 回给主进程（不再裸断连接）——顺带修了非 /prompt 路径的同类缺口：以前 HTTPException
  会冒到 handle_one_request 让连接无响应断开。
  回归：`test_prompt_connection_failure_reroutes_once`、
  `test_prompt_never_reroutes_after_a_response`。
- shim 韧性：每个请求 handler 内 `try/except`，禁止全局退出（`os._exit(0)` 只允许在 stdin EOF 时）；
  崩溃 = `runtime-crashed`，代价是任务作废。

### 11.7 N7 版本漂移防线 ✅（判定与构建流水线已落地；更新后自动重放未做）

LibTV 自动更新会覆盖补丁，comfy 远端升级会改 history 形状。

1. ✅ `verify_patch.py`（取代原设想的 `verify_installation.sh`）：锚点复用 `patch_asar.PATCH_VARIANTS`（1.1.23 / 1.1.22 / 1.1.21）；
   多目标（解包 `main/` + 各 bundle 的 `app.asar`）逐个给 `PATCHED/PATCHABLE/AMBIGUOUS/DRIFT/MISSING-FILE`；
   chunk 哈希改名与受管 `python.exe`↔`shim.py` 漂移单列；`--record/--diff` 维护 `patch-baseline.json`
   （版本 + asar sha256 + 逐锚点状态）；`--apply` 仅在全部 `PATCHABLE` 时重放。
   ⚠️ 未覆盖：远端 `comfyui_version` 探测与 history fixture 复检——后者已挪到契约测试（§9）里跑真 `remote_history.json`。
2. pin 版本策略：把 `app-update.yml` 置只读/删除（需实测确认，不阻断更新流程则改为「更新后必重跑流水线」）。
3. ✅ 流水线脚本化：`patch/build.sh` = extract（每次从零）→ `verify_patch --dir` → `patch_asar.py` → pack 到
   `build/app.asar.patched` → `verify_patch --asar` 复检全 `PATCHED` → 跑 `tests/` 全部测试；
   `--deploy` 才装进 `/tmp/LibTV-<字母>.app`，`--seed-bundle` 用于运行副本被清理后重建。任一步失败即停。

### 11.8 N8 调试落盘改为显式开关 ✅（2026-12-29 收口）

`H3_DEBUG_DIR` 默认 `None`；`_apply_upstream_config()` 从 sidecar 顶层读 `"debug_dir": null|"<path>"`，
只有非空字符串才开启（支持 `~` 展开，非法类型记 `upstream_config.error` 并按关闭处理）。
history 落盘改为 `history-<prompt_id>.json`：URL 中的 prompt_id 先做文件名转义，超长时用 sha256，
同一 prompt 的轮询覆盖自己的文件，不同 prompt 不再互相覆盖。配置只在 shim 启动时读取。

前置修复（2026-12-28，接可观测层时完成）：归一化与落盘**已解耦** —— `_normalize_upload`
原先只在 `if H3_DEBUG_DIR:` 分支里被调用，关掉取证就会破坏 §3.8 契约；现在无条件归一化，落盘只是副作用。
访问日志也已被 `http.request` 事件取代（`log_message()` 不再 print）。

### 11.9 N9 契约回归测试补齐 ✅（上线前必须的三项已完成）

§9 缺口 1–3 已补齐（`tests/test_history_contract.py` / `tests/test_backfill_invariants.py` / `tests/test_upload_contract.py`，
直接 import `shim` 的 `_normalize_history` / `_normalize_upload` / `_backfill_outputs`；`tests/` 里用 `sys.path`
引导到 `../runtime`，跑法 `python3 tests/test_x.py`，无需 pytest）。守的是 §3.6/§3.7/§3.8 三条最脆的契约——都是「远端多一个键就把整条链路打挂」的形态。
产物回写用假上游（`ThreadingHTTPServer`）驱动，同时断言「被请求次数」，因此幂等与不重拉也是可证伪的。
剩余缺口已清零：通路 2 冒烟于 2027-01-02 真跑收口（`ctl smoke` 仍只覆盖通路 1 的生成链，
通路 2 的 models 族失败形态见 §9 表）；多实例与并发回归已由
`test_multi_upstream_routing.py` 覆盖（§11.1、§11.2、§11.6）。

### 11.10 N10 full 四格跑齐（t2v×Turbo #28、t2v×standard #29/#30、r2v×standard #31、r2v×Turbo #32）✅

权重清单已由 `model-license-consent-store` 的 artifact 组坐实（§3.9）。2026-12-29 已只读枚举三台
`/object_info` 与 `/models/{diffusion_models,text_encoders,loras}`，清单一致：

- **Turbo 所需文件已齐且 t2v 已实证**：两个 LoRA 三台均可见。#26 台账为 `request.turbo=true`，
  上游 history 的原始 graph 同时有 `PrimitiveBoolean=true`、frame Turbo LoRA（strength=1）与 8 步分支
  （false 为 20）；生成成功、产物同 sha 回流，复跑 smoke 0 提醒。full 档下的 r2v 4 步 LoRA 已于 #32 实证，
  上游 graph 钉的文件名是 `minimax_h3_ref2v_turbo_4step_v0.1_comfyui_bf16.safetensors`
  （lite × r2v × Turbo 早在 #14 已实证，当时 graph 里是 `minimax_h3_ref2v_turbo_stepsv2_4step`，见 RESEARCH §4.7
  —— 两档的 LoRA 文件名不同，以各自 graph 为准，别互相顶替）。
  当前画布参数区未见独立 Turbo 开关，不能把「找不到 UI」解释为 Turbo 未启用。
- **full 档位可达，且不需要新补丁**（2026-12-29 静态判定）：提交 schema 里 `edition` 是必填枚举
  `["lite","full"]`，画布 Agent 侧的入参名叫 **`quality`**；`node_key` 与 `quality` 都省略时 LibTV 会按
  两档的 stage 排名自动选档 —— 所以「没写档位」不等于「一定跑 lite」。
  闸在 `queryEnvironment`：stage 由 `runtime.ready && models.ready` 决定，否则 `install-required`/`action-required`
  并直接抛错，而 `inspectModels(selection)` **是按档位感知的**（正常安装形态下 full 没装就会被判缺）。
  我方靠补丁 **G4 `Ue runtime inspect -> ready` + `G4 De model inspect -> ready`** 两针绕过（`verify_patch.py` 可判）；
  正因为有这两针，受管 `models/` 空目录才能跑通 lite，full 同理不会触发 LibTV 自己去下载 171 GiB。
- **full 精确权重三件已齐**：`minimax_h3_fl2va_bf16` / `minimax_h3_ref2va_bf16` /
  `qwen3vl_32b_minimax_h3_bf16` 均已下载并按 LibTV artifact catalog 的 SHA-256 **全量校验通过**，
  三台的 `/models/diffusion_models` 与 `/object_info/UNETLoader`（文本编码器为 `CLIPLoader` 族）都能枚举到，
  全程没有重启远端进程。逐次下载台账、校验值与踩坑见 `LibTV-RESEARCH.md` §7。
  远端另有 `minimax_h3_fl2va_pruned_bf16` 与 `qwen3vl_32b_minimax_h3_int8_convrot`，但文件名/artifact 不同，
  在「不改 graph」红线下不能冒充 full；它们只能作为通路 2 的独立实验素材。
- artifact 元数据（落盘长度与 catalog 一致）：fl2va / ref2va full 各 **66,280,487,368 B**，
  BF16 文本编码器 **51,506,295,256 B**，三件合计 **184,067,269,992 B（171.43 GiB）**。
  只覆盖 fl2va 的 t2v/i2v/flf2v 需 **117,786,782,624 B（109.70 GiB）**；两个 Turbo LoRA 各 195,619,303 B。
  **峰值磁盘 ≠ 终态磁盘**：分段续传时临时文件与目标同卷并存，ref2va 单件峰值多占 47.2 GB；
  规划容量要按「已落盘 + 当前件全长」算，不是按终态算。
- 三台共享模型根 `C:\Users\Lenovo\ComfyUI-Shared\models`；D: 虽有空间但不在当前 `extra-model-paths-config`
  搜索路径里，不能只把模型放到 D:。主机 RAM/磁盘余量是 2026-12-29 的现场快照，**不是当前容量承诺**；
  下载规划按「已落盘 + 当前件全长」计算（同卷临时文件会暂时翻倍），逐次校验值与容量过程见 RESEARCH §7。

full 三件就位后，四格均已真跑。**判据一律先读上游原始 graph 的 `UNETLoader`/`CLIPLoader`/步数/LoRA**
（运行中读 `/queue` 运行项，跑完读 `/history/<pid>` 的 `prompt[2]`），不按 LibTV 的 stage 记录或「产物出来了」反推。

| attempt | 格子 | graph 关键证据 | 跨度 |
| --- | --- | --- | --- |
| #28 | full × t2v × Turbo | `fl2va_bf16` + full CLIP，Turbo LoRA，8 步 | 5m32s |
| #29 | full × t2v × standard | 15 节点，无 Turbo 开关/LoRA 分支，20 步；基础模型不变 | 7m54s |
| #31 | full × r2v × standard | `ref2va_bf16`，16 节点，20 步，参考经 `ref_image_0 ← LoadImage` | 563s |
| #32 | full × r2v × Turbo | 21 节点，`ref2v_turbo_4step` LoRA，4 步，基座仍为 ref2va | 158s |

四次 `smoke` 均全项通过。由此只保留这些结论：

- full 真跑时固定单实例（`policy=fixed`），避免三台各自换入 66 GB 权重；提示词显式 `quality=full`，
  省略时 LibTV 可能自动选档。24 GB 4090 + 主机 offload **能完成** full，但 n=1，不作稳定性、速度或画质承诺。
- **Turbo 只改图结构、采样步数与 LoRA 挂载，不改基础模型文件名**；不同档位的 r2v Turbo LoRA 名不同，
  以各自 graph 为准，别互相顶替。
- r2v 只要 **1 张**画布素材；full/lite 是新建节点时的属性，lite 节点不能就地换档；跑前确认参考素材仍在画布上。
  `@` 提及弹层不在 AX 树里，不必走那条路。
- #30 是把已提交成功的 #29 命令重跑了一遍，不是「报错后重试」；是否提交只认台账 `ordinal`（§9 3）。

逐次 sha、回流名、队列与输出见 RESEARCH §7 的 #28/#29/#31/#32 小节；#30 的重复提交纠正也在那里。

### 11.11 N11 统一入口与可观测层 ✅（已收口）

只读层（`doctor/status/tail/explain/snapshot/tui`）、写操作层（`build/up/launch/down/rollback/start`）、
常驻服务（`install-service`）与判定层（`smoke`/`generate`）均已落地并真跑。用法见 §8.6，判据见 §9。

留下的运维约束（踩过才知道，**别改回去**）：
- **LaunchAgent 不能指向仓库里的 `runtime/proxy.py`**：`~/Documents` 归 TCC 管，launchd 起的进程没有
  「文稿文件夹」授权 → 连续 `Operation not permitted`、`state = spawn scheduled`，KeepAlive 退化成每 15 s
  一次的失败重试。装服务必须先把 `proxy.py` + `shim.py` 同步到 `local-h3/proxy/`（后者 `import shim`，
  两个必须同目录）；`doctor` 的「常驻 proxy 副本 == 工作区」就是防这个漂移。
- **常驻进程不能 `nohup … &`**：只挡 SIGHUP，进程仍在调用方进程组里 → 调用方的 Shell 一收尾就被整组杀掉
  （症状：当场三端口在听、几分钟后全空）。一律走 `spawn_detached()`（`os.setsid()` 后 fork，中间进程立刻退出）。
- **`launch` 的等待窗口不能按秒拍**：新拷贝的 bundle 要先过 syspolicyd 评估 + `local-h3` 重建，进程可能
  2 分钟才出现（窗口已放到 180 s）；`app_pid()` 的 pgrep 模式不能加 `$` 锚 —— 主程序名是
  `LibTV Desktop`（带空格），加了就永远匹配不上，会把成功的 `open` 判成失败。
- **`--refresh` 的下限是 2 s，默认 3 s**：热半屏 0.07 s，冷半屏被 `COLD_TTL` 摊平、远端探测另有 `REMOTE_TTL`，
  所以调小间隔不再放大开销（早先「一屏 ≈2 s、别调到 2 s」的说法是分层之前的账）。三盏灯里两盏心跳始终从
  `h3-shim.log`/`h3-proxy.log` 取，**不受 `--src`/`--level` 过滤影响**，否则「只看 main」会把灯变成「没证据」。
- **底栏的体检计数与正文不是同一集合**：底栏统计 `doctor()` 的全部判定，正文只画其中几项（远端族以显存条呈现）。
  差额靠 `undrawn_warns()` 补成「体检告警（正文没画的）」摘要行 —— 少了这一步，`⚠ 体检 0 ERR / 1 WARN`
  就成了屏幕上一个无从对应的数字（实测：`常驻 proxy 副本 == 工作区` 漂移时屏幕上没有任何一行提到它）。
  因此 `TUI_DRAWN_CHECKS` 必须与 `render()` 里的 `pick()` 调用同步改；`test_render_hidden_warn_summary` 锁这个不变量。
- **主屏只画 8/18 项 → `d` 切明细页**：`vendor` 基线、Design 三态、comfy 键、正在生成的任务这类「不阻断但不能
  立刻动手」的判定在主屏没有归属，`d` 那一页按 doctor 原序铺开全量（含 OK/INFO 与 hint），台账 5 行、comfy job、
  端口三列一并挪过去；`design` 视图不铺开（它的 `checks` 已被 `view_health` 过滤，硬塞回去等于把噪音带回来）。
  不变量是 **doctor 每一项都能在 ops ∪ health 某一页上找到**（`test_render_two_pages` 断言）；判据仍只在
  `screen()`/`doctor()` 里算，`render(..., page=…)` 只决定画哪一页。
- **装不下也要吭声**：34 行终端下以前会静默截掉时间线尾部、并把钻取窗口整个丢掉（按 1-9 没反应，看着像键位坏了）→
  `MIN_BODY`/`DRILL_H` 给钻取保底、时间线先按 `ev_max` 收缩，正文仍溢出时底栏显示「↕ a-b/c」，↑↓/jk、Home/End、
  PgUp/PgDn 滚。别退回「放不下就不画且不吭声」。
- **主屏那一屏要回答的是「卡在哪一段」**（§8.6.1）：五段边界与判定只在 `stage_state()` 一处，
  `stage_lines()` 只排版、`stage_json()` 只序列化，所以 TUI、`d` 明细页和 `snapshot --json` 的 `stage` 块必然同结论；
  `explain` **不**再叠第二套段判定（它已有自己的根因证据链，两处判定迟早对不上）。条形 = 已用 ÷ 该段 p50 预算（填满 = 到 p50，整条 `▓` = 已超 p50），不是完成度；原型屏在 `docs/LibTV-TUI-PROTOTYPE.html`。
- **③ 段的活性只认远端推过来的帧**：`remote.progress`/`remote.executing` 新鲜 = 在跑；`remote.status` 的
  `queue_remaining>0` = 在排队（卡的是别人占着这张卡）；两者都没有才轮到手抖的间接证据（shim 心跳失联 /
  `history_polls` 增速）。⚠️ `http.request` 是主进程打到 shim 本地 `/history`，早期版本把它算进活性，
  于是「远端在跑」在远端其实停住时仍然亮绿 —— 别改回去。
- **③ 段的两条证据必须是只读旁路**（§8.6.1）：不改转写字节、不进亲和表、不碰远端队列；事件按 2 s 节流、
  单次 attempt 封顶 120 条，计数改由 30 s 心跳带出。**别为看进度去轮询 `/queue`**（响应带整张图，MiB 级）。
  生产第一次真跑后要认 `ws.probe_closed` 的 `why`：只有 `prompt_done` 才说明远端真的向我们推过帧，`no_101` 则说明探针没通道。
- **同一份 WS 扫描器给第三条线复用时，归属要在「选帧」时判掉**：`_ws_note` 每种帧在一个块里只留最后一帧，
  别人 job 的帧排在后面就会把我们那一帧整个顶掉（进度与收线信号一起丢）；收线后该 `prompt_id` 也**不能立刻**从归属表里删 ——
  同块里紧接着的 `status` 会被当成「不是我们的」（实测：少了一条 `remote.status`）。Design 侧调用必须传 `stats=None`
  （否则两条通路往同一个 `STATS` 里写数），`stats` 的缺省用哨兵对象、调用时才解析成 `STATS`（测试会整体换掉那个字典）。
  记账（`observe_prompt`）在 `_send_response` **之后** —— 观察不许拖慢转发，代价是读台账/事件要轮询等待。
- `launchctl bootstrap` 在受限上下文里回 `Bootstrap failed: 5`，代码退回 `load -w`；改 plist 前先 `bootout`。

---

## 12. 未决问题（需要拍板）

目前有两条需要拍板。已经拍过板的不再留在这张表里（**结论在哪**见下）：

| # | 问题 | 现状 | 建议 |
| --- | --- | --- | --- |
| 1 | LibTV 云 API（tts/人声分离/云端擦除）是否代理 | 未调研 | 另立一条线，不并入本架构 |
| 2 | 受管 `outputs/` 的历史产物清理策略 | 做过一次手工清理：14 个命名空间 → 5 个，37 MB → 11 MB。判据 = 台账 `phase=succeeded` 且 `terminalReason=published` 且**不属于最新 3 个**；`interrupted` 留着当中断证据；删前核对项目侧副本同 md5；台账一律不删 | 要么做成 `ctl prune-outputs`（同判据 + `--keep N`），要么继续手动（磁盘不紧张时不值得做） |

**已收口、别再当未决问题反复讨论**：
- 收尾单次 `h3-observation-failed{failures:1}` 的 smoke 口径 → 已按严格条件降为 WARN：
  attemptId 精确匹配、本 attempt 仅一条、无 `h3-observation-abandoned`、最终 `succeeded/delivered`；
  `abandoned` 本身也纳入主进程失败码。#22/#23 复跑均 exit 0、仅 1 项 WARN。
- 通路 2 是否纳入同一启动器 → `ctl.py` 统一入口 + LaunchAgent 常驻（§8.6、§11.11）。
- `launch_comfyui`/`stop_comfyui` 会不会误起本机 ComfyUI → `stop` 打到 pid=1 无害，agent 侧不用 `launch`（硬规则 4）。
- 通路 2 的载荷是否本地固化 → 两源现取现用，不维护本地 workflow 库（§2.4）。

---

## 13. 术语与符号对照

> 下表保留已逆向的 1.1.21 符号；1.1.22 的直接替换名以 `patch/patch_asar.py` 的
> `PATCH_VARIANTS["1.1.22"]` 为可执行事实源，避免压缩变量改名后两处文档不一致。

| 本文术语 | asar 内符号 / 位置 | 说明 |
| --- | --- | --- |
| 托管环境 | `local-h3-startup-dependencies-*.js` | 本机 H3 私有 ComfyUI fork 的安装/启动/校验主体 |
| 平台闸 G1 | `model-license-consent-store-*.js`（1.1.22-1350 = `…-BfLebLoa.js`）`ea` = `isLocalH3SupportedHost` | `win32` 判定；chunk 名随构建变，别钉死 |
| GPU 闸 G3 | `li` / `Wr` / `verifyAccelerator` | `e.gpu()` kind 判定 |
| 安装态 G4 | runtime inspect `Fe`(1.1.21) / `Ue`(1.1.22)；模型组 inspect `Me`(1.1.21) / `De`(1.1.22)；`Kl`（runtime.json schema） | headSha256/tailSha256 校验；符号名随版本变，`patch_asar.py` 两套锚点各一份 |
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
├── ctl.py     统一入口：doctor/status/tail/explain/snapshot/tui + generate/smoke +
│              build/start/up/launch/down/rollback + design-* 与服务管理（见 §8.6）
├── docs/        LibTV-DESIGN.md（本文）、LibTV-RESEARCH.md（H3 取证与 §7 台账）、MINIMAX-DESIGN.md（第三条线规格）、
│                MINIMAX-DESIGN-RESEARCH.md（第三条线调研 + 会话绑定调试全文）
├── runtime/     shim.py（→ 受管 python_embeded/python.exe）、proxy.py（通路 2 转发器）、
│                design_proxy.py（第三条线：Design 的 18188 反代 + L2 安装链）
├── patch/       patch_asar.py（11 处锚点，单一事实源）、verify_patch.py、build.sh、patch-baseline.json
├── tests/       guardian + history/upload/backfill 契约 + multi_upstream/generate/observability/design_proxy 等
│                 （全部 `tests/test_*.py`，套件与用例数以目录和运行输出为准）
├── reference/   local-h3-startup-dependencies-CcR-3RAh.js（逆向参考）
├── vendor/      app.asar.orig            41,952,234 B（1.1.23-1364）原版备份（gitignore；旧 1.1.22 留档 .1122.bak）
│   └── app.asar.orig.unpacked/           unpacked 兄弟实体目录（asar 的 unpacked 约定按文件名配对，
│                                         缺它 extract 会 ENOENT；也可是指向厂商目录的符号链接）
└── build/       app.asar.patched         唯一补丁产物（gitignore）
```

不在仓库里的三处：`/tmp/libtv_asar`（解包树）、`/tmp/LibTV-<字母>.app`（真正跑着的打过补丁的 bundle，
**名字会变、可能多个并存**，见 §8.6）、`~/Library/Application Support/LibTV/local-h3/`（受管安装树，含部署后的 shim）。

各文件的当前验证状态不再在这里重复维护：测试数量与覆盖以 §9 为准，演进完成度以 §11 为准，
部署副本与受管 shim 是否漂移由 `ctl doctor` 判定。`vendor/` 与 `build/` 都是本地资产，不进 git。

⚠️ 原 `LibTV-patched/`（含 1.0 GB 残破 bundle）已删除；产物迁到 `build/app.asar.patched`。
