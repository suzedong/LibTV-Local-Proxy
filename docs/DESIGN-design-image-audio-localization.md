# MiniMax Design 4.0.24「图片生成 / 音频生成」本地化：只读调研与产品设计

> 状态：**设计建议稿**，非 as-built。未改任何代码，未改 `docs/DESIGN.md`（那份是已成事实的规格）。
> 证据口径：全文以 `【事实】` 标注「从本仓库代码/文档核实到」的结论，每条给 `文件:行号`；
> 以 `【建议】` 标注设计判断。凡仓库不能证实的，一律写「待取证」并给只读取证动作，不做推断式断言。

---

## 0. 一句话结论

- **【事实】** 仓库能证明 Design 4.0.24 存在**两个互不相干的执行面**：云网关（`/api/v1/*` + Vibe DAG，`design.minimax.cn`）与插件托管的本地 ComfyUI（`127.0.0.1:18188`），且**云面的能力清单里明确含「图片 t2i」与「Music-3.0」**（`docs/RESEARCH.md:741-742`）。
- **【事实】** 本地面（`comfyui_local`）在本仓库里**只记录并只实现了一个能力**：`generate_video:local:h3-full-i2v`，template `template:bWluaW1heF9oM19iZjE2X2kydg`（`docs/RESEARCH.md:914-917`、`runtime/design_proxy.py:43-46`）。全仓检索没有任何 `generate_image:*` / `generate_audio:*` / Design 侧音乐模板的记录。
- **⇒【结论·事实边界内】** 图片生成与音频（音乐/音效）生成在 Design 中**当前走的是云 API 面**，不是本地 ComfyUI 工作流；「Design 是否另有 `comfyui_local` 的图片/音频 featured 模板」**本仓库无法证实**，必须先用 §1.4 的只读动作取证，否则后续 L2 设计没有靶子。
- **【建议】** 三层方案可复用，但复用度不均：**L1 传输反代 ≈ 100% 复用（媒体无关，零改动）**；**L2 派生工作流必须先把单模板硬编码重构成模板注册表**；**预检可参数化复用，但占位文件只对 `.safetensors` 成立**。
- **【建议】** 实施顺序上，**「打通 L2 提交（H3 i2v 都还没到 `/prompt`）」必须排在新增模板之前**（`docs/RESEARCH.md:932-943`、`docs/DESIGN.md:768`）；否则新增的图片/音频模板只是又一块未验证面。

---

## 1. 事实：Design 4.0.24 的两个面与两个入口的归属

### 1.1 面 A（云）：请求路径与执行方式

| 项 | 事实 | 证据 |
| --- | --- | --- |
| 基址 | `https://design.minimax.cn`，协议 `/api/v1/*` + Vibe DAG + `cloudGateway`，与 ComfyUI 协议不同层 | `docs/RESEARCH.md:730-734` |
| 图片计费 | `IMAGE_DAG_CREDIT_ESTIMATES` 计费估价表存在于网关补丁点，说明图片生成是带积分的云 DAG | `docs/RESEARCH.md:736-737` |
| 能力覆盖 | 「H3 T2V / 首尾帧 / 图音 R2V、**图片 t2i**、edit、Storyboard DAG、扩图、擦除、360° 全景、**Music-3.0** 等；产物落 `generated_files/`」 | `docs/RESEARCH.md:741-742` |
| 定位 | 本项目**明确不做**面 A（不做云协议转换、不碰计费） | `docs/RESEARCH.md:692-696`、`docs/RESEARCH.md:730` |

**【事实】** 因此「图片生成」「音乐生成」在 Design 里**存在**，其能力登记者是云 DAG；产物由该线项目落到本地 `generated_files/`（`docs/RESEARCH.md:742`）。这条路径与本仓库的劫持点（`127.0.0.1:18188` 的 ComfyUI 协议）**不在同一层**。

### 1.2 面 B（本地）：请求路径与执行方式

| 环节 | 事实 | 证据 |
| --- | --- | --- |
| 后端归属 | 插件固定访问 `127.0.0.1:18188`，由 `hub/start-backend.py` 拉起；画布后端标识 `BACKEND_COMFYUI_LOCAL="comfyui_local"`（通用 ComfyUI） | `docs/RESEARCH.md:705`、`docs/RESEARCH.md:760`、`docs/RESEARCH.md:824-825` |
| 与云模型的分界 | Design 的 H3 是**云端模型**（`MiniMax-H3-Max` / `MiniMax-H3-Max-Turbo`，`backend: minimax_v3`），与本地面并列而非同物 | `docs/RESEARCH.md:826` |
| 提交链 | 画布 `/run` → workspace gateway（实测 `127.0.0.1:8003`，需 workspace claim/instance/generation 头）→ 编辑器编译（`__HILO_COMFYUI_CONVERTER__.convert`，`ComfyUiWorkflowCompilerService`）→ `18188 /prompt` | `docs/RESEARCH.md:830-832`、`docs/RESEARCH.md:935-936` |
| 写路由入口 | app gateway `8001` 对 `/run` 返回 404；只有 workspace gateway 受理 | `docs/RESEARCH.md:935-936` |
| 本地面已记录的能力 | 仅 `generate_video:local:h3-full-i2v` + template `template:bWluaW1heF9oM19iZjE2X2kydg` | `docs/RESEARCH.md:914-917` |
| 代码侧对应该能力 | `H3_WORKFLOW_ID` / `H3_LOCAL_FILENAME` 单例常量 | `runtime/design_proxy.py:43-46` |

### 1.3 两个入口的归属判定（本仓库能给出的最强结论）

**【事实】** 代码与文档中所有与「图片 / 音频 / 音乐」相关的能力描述，都落在**云面**或**LibTV 侧**，没有任何一条落在 Design 的 `comfyui_local`：

| 检索项 | 命中位置 | 归属 |
| --- | --- | --- |
| 图片 t2i | `docs/RESEARCH.md:741` | Design 云面 |
| Music-3.0 | `docs/RESEARCH.md:741` | Design 云面 |
| 远端「图/视频 + Qwen-Image 编辑 + Music3 / Stable Audio 3 音频」 | `docs/RESEARCH.md:108` | **远端集群能力**（不是 Design 能力） |
| 远端出图实测 `minimax_h3_image_t2i_0021{6,7,8}_.png` | `docs/DESIGN.md:141` | LibTV 通路 2 |
| 远端出音 chain `stable_audio_3_medium` + `t5gemma_b_b_ul2` → `SaveAudioAdvanced(..., flac)` | `docs/RESEARCH.md:99-100`、chain 名 `api_audio_stable_audio_3_sfx` 见 `docs/RESEARCH.md:46-47` | LibTV 通路 2 |
| 「图像族编辑/外扩/抠图、**音乐与音效**…只能经通路 2 提交」 | `docs/DESIGN.md:144` | LibTV（说明**远端有**、画布没有） |

**【结论】** 以仓库为证据边界：
1. Design 的图片/音频生成入口 = **云 API（面 A）**；接管它们意味着做云协议转换，与本项目定位冲突（`docs/RESEARCH.md:692-696`）。
2. 若要在**本地**接管，唯一合法形态是「Design catalog 里本来就有对应的 `comfyui_local` featured 模板，我们把它派生到远端模型」——**这一步本仓库没有证据**，属于 P0 取证项（§4）。
3. 仓库能证明的是**远端具备出图/出音的物料基础**（`docs/DESIGN.md:141`、`docs/RESEARCH.md:99-100`），但这只是「能否跑」的物料前提，不等于「Design 有入口」。按仓库既有判据：「有节点 ≠ 能跑，必须先确认权重实装」（`docs/DESIGN.md:144-146`）。

### 1.4 P0 只读取证清单（补齐 §1.3 的空白，全部不改状态）

```bash
# ① 官方 featured 目录里到底有几个模板、分几类（只读）
curl -s 'http://127.0.0.1:8001/api/comfyui/featured-workflows?locale=zh' \
  | python3 -c 'import json,sys; d=json.load(sys.stdin); print(len(d.get("workflows") or []));
[print(w.get("id"), w.get("category"), w.get("installed"), w.get("readiness")) for w in d["workflows"]]'
#   期望输出：除 template:bWluaW1heF9oM19iZjE2X2kydg 外，是否存在 image / audio / music 类模板

# ② 画布模型清单（只读；注意只有 workspace gateway 受理写路由，读能力表用哪个端口需实测）
curl -s 'http://127.0.0.1:8001/api/v3/capabilities?source=model' | python3 -m json.tool | head -80
#   字段口径见 docs/RESEARCH.md:794（workflowId / installed / selectable / readiness / category）

# ③ 客户端里是否存在图片/音频的本地能力 id（不改 app，解包到 /tmp 后 grep）
npx @electron/asar extract "/Applications/MiniMax Design.app/Contents/Resources/app.asar" /tmp/design_asar
grep -o 'generate_[a-z_]*:local:[a-z0-9-]*' -r /tmp/design_asar | sort -u
```

**Exit 判据**：三个入口（图片 / 音乐 / 音效）各自给出「有无 `comfyui_local` 模板 + template id + category」。
有 → 走 §2.3；无 → 本设计止步于 §2.4 的分支 B（不接管，记录为非目标）。

---

## 2. 事实：现有三层对图片/音频的复用度

### 2.1 L1 传输反代：媒体无关，可直接复用（零改动）

| 事实 | 证据 | 对图片/音频的含义 |
| --- | --- | --- |
| 只改写 `GET /system_stats` 的 `system.argv`，其余 HTTP/WS 全透传 | `runtime/design_proxy.py:4-9`、`runtime/design_proxy.py:701-718` | 不关心业务是视频还是图片/音频 |
| 需缓冲的路径白名单只有 `/system_stats`、`POST /prompt`、`POST /upload/image`、`GET /history*` | `runtime/design_proxy.py:968-972` | 图片/音频同样只经过这四个，覆盖完整 |
| 上传一律走 `/upload/image`（r2v 的 `.m4a` 也走它） | `docs/DESIGN.md:230-231`、`docs/RESEARCH.md:658` | 音频参考素材天然被现有逻辑覆盖 |
| 输出项按 `filename` 递归学习，不限媒体类型 | `runtime/design_proxy.py:854-864` | `images[]` / `audio[]` 都能建立 `/view` 亲和 |
| 亲和键 = `prompt_id` → `clientId` → `(type,subfolder,filename)`，`names` 兜底 | `runtime/design_proxy.py:769-775`、`runtime/design_proxy.py:777-805` | 一次出 4 张图/多个音频文件不会串实例（但见风险 R6） |
| `/view` 流式透传 + CORS/PNA 由代理补齐 + 剥 `Sec-Fetch-Site` | `runtime/design_proxy.py:917-949`、`runtime/design_proxy.py:64-74` | flac/png 二进制预览不需要额外处理 |

**【事实】** L1 已经实测到「iframe 编辑器打开、`/api/object_info`、`/api/jobs`、`/api/view` 均 200，WS 101 且收到 `queue_remaining`」（`docs/RESEARCH.md:909-913`）。这些与生成种类无关。

### 2.2 L2 派生工作流：单模板硬编码，必须重构

| 事实 | 证据 |
| --- | --- |
| 模板 id / 本地文件名 / loader 替换表 / 依赖清单 / 预检目录与 marker 全是模块级单例常量 | `runtime/design_proxy.py:43-60` |
| 派生逻辑写死「只在 subgraph 里找 node 6 `UNETLoader` 与 node 13 `CLIPLoader`」 | `runtime/design_proxy.py:224-245` |
| 派生后断言「官方根参数 subgraph 恰好 5 个 widgets」，否则拒绝 | `runtime/design_proxy.py:246-250` |
| `enable` 以官方图 sha 恒定钉住，哈希不符即拒绝（防版本漂移） | `runtime/design_proxy.py:272-279` |
| 拒绝覆盖用户已改的同名工作流；拒绝覆盖他人映射 | `runtime/design_proxy.py:290-306` |
| installs entry 恰好四个键 `local_workflow_id/metadata/graph_sha256/source_sha256` | `runtime/design_proxy.py:283-288`、`docs/RESEARCH.md:917-919` |
| **整表连坐**：任一条目无效，gateway 会把整个 map 当空 | `docs/RESEARCH.md:917-919` |
| metadata 由 zh/en 两个 API 展示项重建，attribution 的 `url` 必须还原成 `{zh,en}` | `runtime/design_proxy.py:158-211`、`docs/RESEARCH.md:920-922` |

**【结论】** L2 的能力形态是「一份模板 = 一组常量 + 一个专用派生函数」，**不能靠加参数塞进第二条模板**，必须抽 `TemplateSpec`。

### 2.3 依赖预检：机制通用、清单与文件格式不通用

| 事实 | 证据 |
| --- | --- |
| 占位文件 = 最小合法 safetensors（1 个 F32 张量、4 字节数据）+ `__metadata__.libtv_h3_preflight` marker | `runtime/design_proxy.py:398-408`、`runtime/design_proxy.py:411-428` |
| 依赖清单目前四项，目录只用 `diffusion_models/text_encoders/vae`，全部 `.safetensors` | `runtime/design_proxy.py:53-58` |
| 占位根 `<data-dir>/h3-preflight-models/`，并 append 到 `model-paths.json.directories`（原文件先备份） | `runtime/design_proxy.py:394-395`、`runtime/design_proxy.py:487-495` |
| disable 先摘目录、只删带 marker 的文件、同名真实文件保留 | `runtime/design_proxy.py:500-541` |
| 预检查的是 Apollo `featured.modelDependencies`，**不是**派生 loader 名 | `docs/RESEARCH.md:924-926` |
| 占位权重只过「存在/结构」检查，**不能采样** | `docs/DESIGN.md:748-751`、`docs/RESEARCH.md:931` |

**【建议】** 预检机制可参数化复用；但 `safetensors` 占位是**格式绑定**的——图片/音频模板若依赖 `.ckpt/.gguf/.pth/.bin`，占位法直接失效（必须走「真实权重」或新增 per-format 生成器）。

### 2.4 ctl 面与可观测面

| 事实 | 证据 |
| --- | --- |
| 现有命令只有 `design-up/down/status` + `design-h3-i2v {status,enable,disable,preflight-enable,preflight-disable}` | `docs/DESIGN.md:719-728`、`ctl.py:2027-2062` |
| `design-h3-i2v` 的离线夹具参数 `--official-detail/--featured-zh/--featured-en` 已具备，per-template 化可直接沿用 | `ctl.py:2059-2061` |
| `design-up` 常驻用 `nohup … &` | `ctl.py:1544-1546` |
| 而 LibTV 常驻 proxy 走 `spawn_detached()` | `ctl.py:1708`、`ctl.py:1389` |
| `doctor()` 只查 LibTV（补丁产物/proxy/远端/台账），明确排除 `design_proxy.py` | `ctl.py:351`、`ctl.py:224` |
| Design 事件流 `<data-dir>/design-proxy.jsonl`，`ctl` 未提供 `tail/explain/smoke` 等价物 | `docs/DESIGN.md:737` |

**【事实】** Design 目前没有健康门禁；新增图片/音频模板后，「装了没装、映射是否仍有效」只能靠人手看 JSON。

---

## 3. 设计建议

### 3.1 通用抽象：`TemplateSpec` + sidecar（P1，行为不变的纯重构）

**【建议】** 把 `design_proxy.py` 的六个单例常量收成一份声明式注册表，落在 `<data-dir>/design-templates.json`（与 D6「配置走 sidecar、不靠环境变量」一致，见 `docs/DESIGN.md:357`）；`ctl.py` 是唯一写入口，程序不自动改配置。

| 字段 | 现常量来源 | 说明 |
| --- | --- | --- |
| `slug` | 新增（现为命令名 `h3-i2v`） | 命令与文件名用；不含中文 |
| `templateId` | `H3_WORKFLOW_ID`（`design_proxy.py:43`） | 官方 catalog id，只读获得，不手写 |
| `capability` | `docs/RESEARCH.md:915` 的 `generate_video:local:h3-full-i2v` | 仅用于状态展示与验收断言 |
| `mediaKind` | 新增 | `video / image / audio`，只影响观测与分组，不改协议 |
| `localFilename` | `H3_LOCAL_FILENAME`（`:46`） | 写入 `userdata/user/default/workflows/` |
| `sourceSha256` | `H3_EXPECTED_SOURCE_SHA256`（`:44`） | 必须是注册能力要求的官方源哈希，不能填派生图哈希 |
| `officialGraphSha256` | `H3_OFFICIAL_GRAPH_SHA256`（`:45`） | 防版本漂移的 pin；每模板一套 |
| `modelSwaps[]` | `H3_MODEL_SWAPS`（`:47-52`） | `{nodeId, nodeType, from, to, namedKey}`，**文件名必须取自远端 loader 可选项**，不得凭命名推断（`docs/DESIGN.md:145-146`） |
| `rootWidgets` | 硬编码 5（`:248`） | per-template 断言值，音频/图片模板的根参数槽位数量与语义不同 |
| `dependencies[]` | `H3_OFFICIAL_DEPENDENCIES`（`:53-58`） | `{directory, name, format}`；`format != safetensors` → 预检不写占位 |
| `preflight{dirname,marker}` | `H3_PREFLIGHT_DIRNAME/MARKER`（`:59-60`） | 每模板独立 marker，保证 disable 只删自家文件 |
| `upstreams[]` | 新增（可选） | 实例白名单；图片/音频大模型可避开显存吃紧的 8002 |

**【建议】** 向后兼容只做一条硬要求：`design-h3-i2v` 保留为 `design-template h3-i2v` 的别名，且 P1 结束时
旧命令产出的 `featured-workflow-installs.json` 与 `design-h3-i2v-remote.json` **逐字节不变**（用 sha 对比作验收）。

### 3.2 图片生成接入设计

**前置分支（由 §1.4 决定）**

- **分支 A：catalog 里存在 `comfyui_local` 图片模板** → 走 L2，与 H3 i2v 同构。
- **分支 B：只有云模板** → **不接管**。理由与 `docs/DESIGN.md:41-42` 的非目标同构：接管即等于做云协议转换 + 碰计费（面 A）。替代方案是既有的通路 2（`run_workflow` + `place_local_asset`，`docs/DESIGN.md:41`），但要明确它**不在 Design 画布内**，不能算「Design 入口本地化」。

**分支 A 的接入设计（【建议】）**

| 维度 | 设计 |
| --- | --- |
| 模板映射 | 不改官方 id；`local_workflow_id = "user:" + base64url(文件名去 padding)`（沿用 `design_proxy.py:219-221`）；installs 只增自己那一条键 |
| 派生图改动 | **只替换 loader 的文件名**（扩散模型 + 文本编码器），保留根参数、采样器、连线、`SaveImage`/`ResolutionSelector`；根 widgets 数量按 `rootWidgets` 断言，不套 5 |
| 预检模型 | 以 Apollo `modelDependencies` 为准（`docs/RESEARCH.md:924-926`），逐项建占位；新增 `format` 判定，非 `.safetensors` 直接拒绝写占位并报 ERR（不静默降级） |
| ctl 命令 | `design-template enable image-t2i --official-detail … --featured-zh … --featured-en …`；`--dry-run/--json` 语义与现 `design-h3-i2v` 一致 |
| 配置项 | `mediaKind:"image"`、`dependencies[]`、`preflight.dirname = "design-image-preflight-models"`、`upstreams`（建议默认排除 8002） |
| 不做 | 不改 graph 结构、不注册自定义节点、不改产物名（`docs/DESIGN.md:144-146` 的长期判据） |

### 3.3 音频生成（音乐 / 音效）接入设计

**【事实】可用物料**：远端已有音频链形态——`stable_audio_3_medium` + `t5gemma_b_b_ul2` → `KSampler(uni_pc_bh2, 30 steps, cfg 7)` → `SaveAudioAdvanced(..., flac)`（`docs/RESEARCH.md:99-100`），远端模型池含 Music3 / Stable Audio 3（`docs/RESEARCH.md:108`），LibTV 侧 chain 名为 `api_audio_stable_audio_3_sfx`（`docs/RESEARCH.md:46-47`）。

**【建议】** 与图片同构，但有四处必须区别对待：

| 差异点 | 设计 |
| --- | --- |
| 入口是两条（音乐 / 音效） | 视为两个独立模板（`music` / `sfx`），不要合并：采样模型、步数、时长参数不同，合并会让派生图断言失真 |
| 根参数槽位不同 | `rootWidgets` per-template；派生图断言只校验「与官方图一致」，不校验具体值 |
| 产物是 `audio[]`（flac） | L1 无需改（`_learn_files` 递归任意 `filename`，`design_proxy.py:854-864`）；验收需加「Content-Length == 文件大小 + sha256 一致」断言 |
| 参考音频上传 | 走 `/upload/image`（`docs/DESIGN.md:230-231`、`docs/RESEARCH.md:658`），L1 无需改；但见风险 R6 的 `names` 串号 |
| 预检依赖可能含非 safetensors（音频 VAE / 文本编码器） | `format` 判定不通过就**不写占位**，改为「要求真实权重」；宁可 readiness 停在 missing，也不要伪造成 ready（`docs/DESIGN.md:748-751` 的教训） |

### 3.4 不变量与拒绝策略的泛化（不能放松）

**【建议】** 现有四条拒绝在泛化后必须逐条保留，并且**每条都要有负例测试**：

1. 官方图 sha 未知 → 拒绝派生（`design_proxy.py:272-279`）
2. 同路径已有异内容（用户改过）→ 拒绝覆盖（`design_proxy.py:290-298`）
3. 目标 template 已被映射到别的 local id → 拒绝覆盖（`design_proxy.py:303-306`）
4. 占位只删带 marker 的文件，同名真实文件保留（`design_proxy.py:512-513`）

**【建议】新增第五条**：`design-template verify` 必须**逐条**校验 installs 表里**所有** entry（不只自己那条），因为任一条坏 entry 会让 gateway 把整表当空（`docs/RESEARCH.md:917-919`）——这是本设计里唯一能防「加了音频、把视频也搞没」的手段。

### 3.5 ctl 命令面（【建议】）

```bash
python3 ctl.py design-template list                       # 列出注册表 + 每条 mapped/graphMatches/preflight
python3 ctl.py design-template status <slug> [--json]
python3 ctl.py design-template enable <slug> [--dry-run|--json] \
        [--official-detail F --featured-zh F --featured-en F]
python3 ctl.py design-template disable <slug> [--dry-run|--json]
python3 ctl.py design-template preflight-enable <slug> [--dry-run|--json]
python3 ctl.py design-template preflight-disable <slug> [--dry-run|--json]
python3 ctl.py design-template verify [--json]            # 只读：整表逐条校验，有坏 entry 则 exit 1
python3 ctl.py design-h3-i2v …                            # P1 起等价于 design-template <h3-i2v>
```

**【建议】** 新增配置项（sidecar，全部可 `--dry-run` 打印真实命令行）：

| 配置项 | 默认值 | 来源/理由 |
| --- | --- | --- |
| `--data-dir` / `HUB_PLUGIN_DATA_DIR` | `~/.hub/plugin-data/comfyui` | 沿用 `design_proxy.py:37-38`、`:1100` |
| `--install-dir` | 同 `--data-dir` | 沿用 `design_proxy.py:570-571` |
| `--plugin-dir` | `/Applications/MiniMax Design.app/…/bundled-plugins/comfyui` | 沿用 `design_proxy.py:39` |
| `--upstream` | `10.203.3.52:8000/8001/8002` | 沿用 `design_proxy.py:40` |
| `--port` | `18188` | 沿用 `design_proxy.py:41` |
| `--gateway` | `http://127.0.0.1:8001` | 沿用 `design_proxy.py:42`；**注意提交必须走 workspace 8003**，见 R5 |
| `design-templates.json` | 仅一条 `h3-i2v`（与现常量等值） | 新增；默认值必须让 P1 零行为变更 |

---

## 4. 验收标准（可自动判定，逐条对应命令）

### A 层：L1（与模板无关，图片/音频共用）

| # | 断言 | 判定方式 |
| --- | --- | --- |
| A1 | 提交成功：`design-proxy.jsonl` 出现 `POST /prompt` 且 `status=200`，随后 `prompt_id` 可查 `/history` | `grep '"path": "/prompt"' <data-dir>/design-proxy.jsonl` |
| A2 | 实例亲和：同一 `prompt_id` 的 `/history`、`/view` 事件 `upstream` 字段与提交时相同 | 同一 JSONL 内按 prompt 关联 |
| A3 | 图片产物：`/view?filename=*.png` 200，字节 sha256 与远端 `outputs` 中文件一致 | `curl` + `shasum -a 256` 双侧对比 |
| A4 | 音频产物：`/view?filename=*.flac` 200 且 `Content-Length == 文件大小`，sha256 一致 | 同上 |
| A5 | 无 4xx/5xx：整段事件流内 `status >= 400` 计数为 0（403 的 `Sec-Fetch-Site` 回归除外） | JSONL 过滤 |
| A6 | 现有 9 项回归全绿 | `H3_LOG_DIR=/tmp/h3_test_logs python3 tests/test_design_proxy.py` |

### B 层：L2（每模板各一套）

| # | 断言 | 判定方式 |
| --- | --- | --- |
| B1 | catalog 三字段 `installed=true / selectable=true / readiness=ready`，且 `dependencyAvailability` 逐项 `available=true` | `design-template status <slug> --json` 的 `catalog` 段（沿用 `ctl.py:1621-1626`） |
| B2 | **18188 出现新的 `POST /prompt`**（当前 H3 i2v 都还没跨过这一步，`docs/RESEARCH.md:932-943`） | JSONL + 远端 `/queue` |
| B3 | 远端 `/history` 有产物、`/view` 可取回、画布节点出现该资产 | 远端 `/history` + 画布目视 |
| B4 | 拒绝策略：未知官方 sha / 用户改动同路径文件 / 映射被他人占用，三种情况 `enable` 必须非零退出 | 三条负例脚本 |
| B5 | 幂等：二次 `enable` → `changed=false, applied=false`，两文件 sha 不变 | 现 `test_h3_install_is_hashed_idempotent_and_reversible` 泛化（`tests/test_design_proxy.py:306-351`） |

### C 层：回滚与整表健康

| # | 断言 | 判定方式 |
| --- | --- | --- |
| C1 | `disable <slug>` 后 installs 其余 entry 逐条仍有效 | `design-template verify` exit 0 |
| C2 | `preflight-disable <slug>` 后 `model-paths.json` 与备份**字节相等**，只删带 marker 的占位 | 文件 diff + `removedFiles` 计数 |
| C3 | 工作流文件保留（只摘映射不删文件） | 现行为 `design_proxy.py:374-375` |

### D 层：负例（证明验收不是橡皮章）

| # | 负例 | 期望 |
| --- | --- | --- |
| D1 | 手工往 installs 表注入一条 `attribution.url` 不是 `{zh,en}` 的 entry | `design-template verify` exit 1 并指名坏 entry（证明整表连坐风险被覆盖） |
| D2 | 只做预检占位、不换真实权重就去跑官方 BF16 图 | 必须失败（`docs/DESIGN.md:748-751`），验收里要有这一条作为「readiness ≠ 能跑」的护栏 |
| D3 | 音频模板依赖为非 safetensors 时执行 `preflight-enable` | 必须报 ERR 并拒绝写占位（不允许静默跳过） |

---

## 5. 主要风险（全部有证据，按杀伤力排序）

| # | 风险 | 证据 | 影响 | 缓解（建议） |
| --- | --- | --- | --- | --- |
| R1 | **installs 整表连坐**：新增的图片/音频 entry 只要一条不合法，gateway 会把整张 map 当空 → 连 H3 i2v 一起消失 | `docs/RESEARCH.md:917-919` | 已在跑的视频入口被新功能带崩 | 新增 `design-template verify` 逐条校验 + D1 负例 + 灰度（一次只 enable 一条） |
| R2 | **L2 提交从未到达 `/prompt`**：两次 `/run` 均 200+delivered，90 s 后 `Timed out waiting for ComfyUI to queue workflow`，18188 无新 `POST /prompt` | `docs/RESEARCH.md:932-943`、`docs/DESIGN.md:768` | 新模板会继承同一个未解问题，等于放大未验证面 | **把打通提交排在新增模板之前**（P2 → P3） |
| R3 | **预检占位 ≠ 可采样**：占位只过存在/结构检查 | `docs/DESIGN.md:748-751`、`docs/RESEARCH.md:931` | 误把 `readiness=ready` 当生成成功 | 验收 B3 必须真采样 + 产物 sha 比对；D2 负例常驻 |
| R4 | **占位机制是 safetensors 专属** | `runtime/design_proxy.py:398-408`、依赖清单全 `.safetensors`（`:53-58`） | 音频/图片依赖若为 `.ckpt/.gguf/.bin`，预检直接不可用 | 增加 `format` 判定，非 safetensors 只报 missing，不伪造 ready |
| R5 | **写路由只在 workspace gateway（8003）**，app gateway 8001 返回 404；而代码默认 `DEFAULT_GATEWAY=8001` | `docs/RESEARCH.md:935-936`、`runtime/design_proxy.py:42` | 脚本化验收会「读得到、写不进」，误判为链路坏 | 读/写两个 gateway 分开配置；验收脚本显式标注端口与所需 workspace 头 |
| R6 | **`names` 兜底是全局文件名映射**，跨模板同名产物（如 `ComfyUI_00001_.png`）会互相覆盖 → `/view` 取错实例 | `runtime/design_proxy.py:846-852`、`:769-775` | 图片批量出图 + 音频并存时串片 | `/view` 优先精确键 `(type,subfolder,filename)`，仅在精确 miss 且**单客户**时才用 `names`；多模板下建议禁用该兜底 |
| R7 | **常驻方式不一致**：`design-up` 用 `nohup … &`，LibTV proxy 用 `spawn_detached()` | `ctl.py:1544-1546` 对比 `ctl.py:1708`、`ctl.py:1389`；AGENTS.md 已记录 nohup 的失败形态 | 音频任务分钟级，Shell 收尾可能整组被杀 | P5 统一改 `spawn_detached()`（属写操作，需授权） |
| R8 | **单 client 边界**：不聚合 `/queue`、不复制上传 | `docs/DESIGN.md:738`、`docs/RESEARCH.md:900-903` | 图片 + 音频同时跑时，UI 队列视图不完整 | 作为已知边界写进验收说明；真要并发再上会话路由 |
| R9 | **版本漂移**：`current.json` / `backend-state.json` 必须跟随 `backend-bundle.json` 三值 | `docs/DESIGN.md:731-735`、`docs/RESEARCH.md:875-876` | Design 或插件升级后全链路失效 | 每次升级先 `design-status` 核对三值，再谈模板回归 |
| R10 | **无健康门禁**：`doctor` 不覆盖 Design，无 `tail/explain/smoke` 等价物 | `ctl.py:351`、`ctl.py:224`、`docs/DESIGN.md:737` | 模板多了以后「哪条坏了」只能手看 JSON | P5 给 `doctor` 加 design 段（18188/argv/state/逐条 verify） |
| R11 | **远端显存**：8002 曾低至 1.0/24 GB free；L1 是轮询选路，不按显存 | AGENTS.md 已知坑、`docs/RESEARCH.md:109` | 音频/图片大模型加载 OOM，任务卡 running | `TemplateSpec.upstreams` 实例白名单；验收记录每条模板实际落点 |

---

## 6. 建议的实施顺序

| 阶段 | 内容 | Exit 判据 | 是否动代码 |
| --- | --- | --- | --- |
| **P0 取证** | 跑 §1.4 三条只读命令；产出「图片/音乐/音效 是否有 `comfyui_local` 模板」的结论表 | 每个入口都有「有/无 + template id + category」；无则本设计止步分支 B | 否 |
| **P1 抽象** | `TemplateSpec` + `design-templates.json` + `design-template` 命令族 + `design-h3-i2v` 别名 | `tests/test_design_proxy.py` 9 项全绿；新旧 `enable` 产物两文件 sha 逐字节相等；`design-h3-i2v status` 输出与改造前一致 | 是（纯重构，零行为变更） |
| **P2 打通 L2 提交** | 定位「gateway 收单 → 编辑器打开/编译 → `/prompt`」断点，把 H3 i2v 真跑到产物回流 | 18188 出现 `POST /prompt`；远端 `/queue` → `/history` → `/view` 全链；画布节点出现资产（补 `docs/DESIGN.md:768` 的缺口） | 是 |
| **P3 图片** | 分支 A 成立时接入一条图片模板 | A1–A6 + B1–B5 + C1–C3 全绿；含 D1/D2 负例 | 是 |
| **P4 音频** | 音乐、音效各一条；`format` 预检判定 | 同上 + A4（flac 校验）+ D3 负例 | 是 |
| **P5 门禁与常驻** | `doctor` design 段、`design-tail/explain` 或复用现有事件流、`spawn_detached` 常驻 | `doctor` 无 ERR；design 段能指出坏 entry；常驻进程在 Shell 退出后仍存活 | 是 |

**顺序理由（【建议】）**：
1. P0 先做，是因为「有没有靶子」决定后面三阶段是否成立；跳过它就会把云 API 的入口误当本地模板来设计。
2. P1 先做，是因为图片/音频各要一套常量，若不先抽象，会复制出第三、第四份 `enable_*` 函数，届时 R1（整表连坐）几乎必然发生。
3. P2 先于 P3/P4，是因为 `docs/RESEARCH.md:932-943` 的失败点在 gateway 与编辑器之间，与模板内容无关；不解决它，新模板只会增加「readiness 绿但出不了片」的面积。
4. P5 最后做，是因为在只有一条模板时手工看 JSON 尚可接受；模板到 3–4 条后必须自动化，否则 R1/R10 会同时发作。

---

## 7. 明确不做的部分（与仓库既有边界一致）

- 不接管 Design 云 API、不做云协议↔ComfyUI 转换、不碰积分/计费（`docs/RESEARCH.md:692-696`、`docs/RESEARCH.md:730-734`）。
- 不改 graph 结构、不注册自定义节点、不改产物名（`docs/DESIGN.md:144-146`）。
- 不因为「远端能出图/出音」就推断「Design 有这个入口」——必须走 P0 取证（`docs/DESIGN.md:145`）。
- 不在未授权情况下重启/改动运行中的托管环境，不做 `git commit/push`。

---

## 8. 证据索引（file:line）

**Design 应用面**
- `docs/RESEARCH.md:700-708` 两个面总表（面 A 不做 / 面 B 唯一目标）
- `docs/RESEARCH.md:730-734` 面 A 基址与协议（`/api/v1/*` + Vibe DAG）
- `docs/RESEARCH.md:736-737` `IMAGE_DAG_CREDIT_ESTIMATES`（图片计费估价）
- `docs/RESEARCH.md:741-742` 云面能力覆盖（图片 t2i、Music-3.0）
- `docs/RESEARCH.md:794` `/api/v3/capabilities?source=model` 字段（含 `category`，🔶 未验证）
- `docs/RESEARCH.md:824-826` `comfyui_local` 是通用 ComfyUI；Design 的 H3 是云模型 `minimax_v3`
- `docs/RESEARCH.md:830-832` 离屏编译器 `__HILO_COMFYUI_CONVERTER__`
- `docs/RESEARCH.md:909-913` L1 真 app：编辑器/object_info/jobs/view/WS 101
- `docs/RESEARCH.md:914-919` 唯一本地能力 id、template、双哈希、installs 整表连坐
- `docs/RESEARCH.md:920-931` metadata 严格校验、预检用 Apollo modelDependencies、readiness=ready
- `docs/RESEARCH.md:932-943` 两次 `/run` 未到 `/prompt`（workspace 8003；app 8001 404）
- `docs/DESIGN.md:710-756` §8.7 Design L1/L2 as-built
- `docs/DESIGN.md:768` Design 测试行与缺口
- `docs/DESIGN.md:41-42` 非目标（画布外能力、云 API）
- `docs/DESIGN.md:144-146` 画布没有的远端能力只能走通路 2；「有节点≠能跑」

**远端能力物料（证明远端能出图/出音，不证明 Design 有入口）**
- `docs/DESIGN.md:141` 远端实测出片 `minimax_h3_image_t2i_0021{6,7,8}_.png`
- `docs/RESEARCH.md:46-47` LibTV chain 命名 `api_audio_stable_audio_3_sfx`
- `docs/RESEARCH.md:99-100` 音频链路 `stable_audio_3_medium` + `t5gemma_b_b_ul2` → `SaveAudioAdvanced(flac)`
- `docs/RESEARCH.md:108` 远端模型池能力偏向（含 Music3 / Stable Audio 3）
- `docs/RESEARCH.md:658` 图片与 `.m4a` 都走 `/upload/image`

**实现**
- `runtime/design_proxy.py:4-9` L1 三件事与「不接管云 API」
- `runtime/design_proxy.py:37-42` 默认数据目录/端口/网关/上游
- `runtime/design_proxy.py:43-60` H3 单例常量（模板/文件名/替换表/依赖/预检）
- `runtime/design_proxy.py:158-211` zh/en → metadata 重建
- `runtime/design_proxy.py:219-221` `user:` + base64url 本地 id
- `runtime/design_proxy.py:224-250` 派生图（只换 node 6/13；根 subgraph 5 widgets 断言）
- `runtime/design_proxy.py:269-326` enable（sha 钉住/拒绝覆盖/写 installs）
- `runtime/design_proxy.py:394-408` 占位 safetensors 字节
- `runtime/design_proxy.py:441-449` 依赖文件状态机
- `runtime/design_proxy.py:467-497` preflight-enable
- `runtime/design_proxy.py:500-541` preflight-disable
- `runtime/design_proxy.py:641-648` `backend-state.json` 形状
- `runtime/design_proxy.py:701-718` `/system_stats` 只改 argv
- `runtime/design_proxy.py:769-805` 亲和选择
- `runtime/design_proxy.py:846-864` 文件/`names` 映射与递归学习
- `runtime/design_proxy.py:917-949` 响应头与流式透传
- `runtime/design_proxy.py:968-972` 缓冲白名单

**ctl 与门禁**
- `ctl.py:1481-1519` design 路径/健康/命令行拼装
- `ctl.py:1522-1562` `design-up`（`nohup` 常驻）
- `ctl.py:1616-1687` `design-h3-i2v` 五个 action
- `ctl.py:2027-2062` design 子命令参数面
- `ctl.py:1708` LibTV proxy 用 `spawn_detached()`
- `ctl.py:351` doctor 明确排除 `design_proxy.py`
- `tests/test_design_proxy.py:306-351` 派生图安装的幂等/双哈希/可逆基线
