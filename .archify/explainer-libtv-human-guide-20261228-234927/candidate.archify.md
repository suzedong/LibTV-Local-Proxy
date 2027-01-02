# 把三张 RTX 4090 接进 LibTV：一份能看懂、能运维的全链路指南

这套方案的核心不是改写生成图，而是在运行时替换 ComfyUI 入口。LibTV 仍提交原来的 workflow，远端 4090 负责推理，shim 负责让本地协议、历史记录和产物交付满足原生校验。

- **产品主线**：LibTV 画布的“本机 H3”经 asar 门禁补丁与 `shim.py` 接入远端，四种视频输入模式均已真跑。
- **Agent 主线**：comfy-mcp 的 35 个工具经 comfy-cli 操作同一批远端；`models` 族必须经过本机 `proxy.py`。
- **独立第三线**：MiniMax Design 经 `18188` 反代和自己的模板、状态根接入，不属于 LibTV 的第三种通路。
- **阅读原则**：本地 `ready`、远端权重齐全、真实采样成功是三件不同的事；当前现场始终以 `python3 ctl.py doctor` 和 `status` 为准。

@answer scope="文档快照：2026-12-28 · LibTV 1.1.21 · Design 4.0.24 · 远端 ComfyUI 0.49.3 × 3"
@meta locale=zh-CN style=editorial
@source design title="LibTV Local Proxy 设计与 as-built 规格" path=docs/LibTV-DESIGN.md lines=1:1333
@source research title="LibTV 逆向、实测与 attempt 台账" path=docs/LibTV-RESEARCH.md lines=1:1017
@source design-spec title="MiniMax Design 第三条线设计与运维" path=docs/MINIMAX-DESIGN.md lines=1:305
@source design-research title="MiniMax Design 调研与画布会话调试" path=docs/MINIMAX-DESIGN-RESEARCH.md lines=1:808

## 先分清三条接入线 {#three-lines}

三条线共享 `10.203.3.52:8000`、`:8001`、`:8002` 和远端模型池，但启动方式、协议改造和产物目录不同。把它们混为一谈，是排障时最常见的起点错误。上游是单一入口：`10.203.3.52` 与 `121.17.49.99` 本是同一批实例的两条物理链路入口，业务上不区分。但公网口（`121.17.49.99` 的端口转发）已在路由器侧关闭——此前经无认证 `/prompt` 入侵过挖矿程序。所以只连 `runtime/shim.py` 里 `UPSTREAM_HOST` 那一个地址；换地址改 shim.py，三条线一起跟上。[](source:design)[](source:design-spec)

@architecture id=three-routes title="三条接入线与共享 GPU 集群"
| app | LibTV 画布与主进程 | frontend |
| shim | 本机 H3 shim | security |
| agent | Canda Agent | frontend |
| mcp | comfy-mcp 与 CLI | backend |
| proxy | TCP proxy 8188–8190 | backend |
| design | MiniMax Design | frontend |
| dproxy | Design proxy 18188 | security |
| gpu | 远端 ComfyUI ×3 | cloud |
| pool | 共享模型池 | database |
| app > shim | 原生 H3 协议 | emphasis |
| shim > gpu | HTTP 与 WS | emphasis |
| agent > mcp | 35 个工具 |  |
| mcp > gpu | run 与 jobs 直连 |  |
| mcp > proxy | models 族 |  |
| proxy > gpu | TCP 转发 |  |
| design > dproxy | 固定 18188 |  |
| dproxy > gpu | HTTP 与 WS |  |
| gpu > pool | 同名权重 |  |

| 线路 | 谁使用、怎么到达远端 | 产物与边界 |
| --- | --- | --- |
| 通路 1：本机 H3 | LibTV 主进程 spawn 受管 `python.exe`，实际执行单文件 `shim.py`；端口随机 | 自动回写受管 `outputs/`，再交付到项目 `resources/`；含 Guardian、history 和上传归一化 |
| 通路 2：comfy-mcp | Agent 调 MCP；run、jobs、workflow、templates 读 comfy-cli `background` 键直连远端 | `fetch_outputs` 写项目 `comfy_out/`；models 族硬编码 `127.0.0.1:8188`，所以 `proxy.py` 是必经件 |
| Design 第三线 | Design 插件访问固定 `127.0.0.1:18188`，由 `design_proxy.py` 转发 | 状态根是 `~/.hub/plugin-data/comfyui/`；不做 Guardian、history 归一化或 H3 产物回写 |

两条 LibTV 通路互不依赖：shim 停了，画布 H3 不可用，但通路 2 仍可提交；`proxy.py` 停了，主要影响 models 族。三条线同时使用时会共享 GPU、排队和权重驻留状态。

## 目标是“骗过环境”，不是再造一个云端 {#scope}

已验证的目标是让 macOS 上的 LibTV 本地 H3 入口可用，并让 t2v、i2v、r2v、flf2v 的产物沿原生路径回到画布。整条链路不消耗云端生成积分，但本地 H3 的成片仍可能按 LibTV 产品规则上传云端审核；提示词优化也可能调用云端服务。[](source:research)

| 做什么 | 明确不做什么 |
| --- | --- |
| 放行 macOS、arm64、GPU、安装态和磁盘等本地门禁 | 不修改 LibTV 生成的 graph、节点、连线、模型名或产物名 |
| 用真实远端响应维持 ComfyUI 服务，只改写必要字段 | 不注册自定义节点，不把远端所有能力塞进画布选择器 |
| 让输入、history、产物坐标和文件权限满足原生校验 | 不代理 TTS、人声分离、云端擦除等 LibTV 积分 API |
| 用 comfy-mcp、模板和槽位覆盖画布外的远端工作流 | 不替代素材理解、剪辑合成、画布编排或导演台 |
| 为单机单人提供可重建、可观测、可回滚的部署 | 不承诺双机高可用、多用户或跨网段无鉴权暴露 |

纯网络层“假 ComfyUI 骗过本机模型开关”已被证伪：平台和 GPU 判断硬编码在主进程 JS 中，没有环境变量后门。因此通路 1 必须同时处理门禁补丁和 Guardian 协议。

## 一次 H3 生成怎样完成 {#lifecycle}

主进程先启动 shim，再完成身份证明和健康检查。真正提交后，shim 同时负责 WS 进度、history 轮询和产物回写；文件必须先落盘，才能向主进程报告 completed。[](source:design)

@sequence id=h3-lifecycle title="LibTV 本机 H3 的启动、提交与交付"
| actor main | LibTV 主进程 | frontend |
| actor shim | H3 shim | security |
| actor upstream | 远端 ComfyUI | cloud |
| actor disk | 本地输出目录 | database |
| main | shim | spawn，56 B bootstrap |
| shim | upstream | GET /object_info |
| upstream | shim | 1403 个节点名 | return |
| shim | main | fd 3 attestation，然后 close(3) | emphasis |
| main | shim | challenge 与签名 /system_stats |
| main | shim | /upload/image 与 POST /prompt |
| shim | upstream | 剥离签名头后原样转发 |
| main | shim | 轮询 GET /history/prompt_id |
| shim | upstream | 查 history 并经 /view 取成片 |
| shim | disk | 临时文件在 outputs 外，原子替换进命名空间 |
| shim | main | 归一化 history，再返回 completed | return |
| main | disk | 校验文件并复制到项目 resources | emphasis |

@steps id=lifecycle-steps
| spawn | 启动与证明 | shim 读取 56 B bootstrap，拉取远端节点，在随机本地端口提供服务，并通过 fd 3 发送 attestation。 | h3-lifecycle | shim |
| ready | 握手与健康检查 | challenge 响应必须空 body、凭证放响应头；`/system_stats` 只改写 OS、embedded Python、Torch 和首个设备类型等必要字段。 | h3-lifecycle | main |
| generate | 上传、提交与进度 | 输入先到远端；`/prompt` 不改 graph，`/ws` 透传执行进度。 | h3-lifecycle | upstream |
| deliver | 先回写再完成 | `/view` 下载的成片先进入受管命名空间，随后 history 被裁成合法键集；主进程再交付到项目资源目录。 | h3-lifecycle | disk |

## 四种视频模式与素材边界 {#capabilities}

t2v、i2v、r2v、flf2v 都已有 succeeded、published、delivered 的实测记录。flf2v 不是独立节点类，而是在 `MiniMaxH3ImageToVideo` 上同时连接首帧和尾帧；r2v 使用 `MiniMaxH3ReferenceToVideo` 与另一套 ref2va 权重。[](source:design)[](source:research)

| 模式 | 接线与素材 | 实测要点 |
| --- | --- | --- |
| t2v | 不填首帧；图片、视频、音频均为 0 | 与 i2v、flf2v 共用 fl2va frame 权重，不存在独立 t2v UNET |
| i2v | 恰好 1 张图，接 `first_frame` | gen 6 出片 2,754,888 B；736×1312、24 fps、5.17 s |
| flf2v | 恰好 2 张图，分别接 `first_frame` 与 `last_frame` | 输出末帧对尾帧 PSNR 28.73 dB，错配方向对照仅约 8.5–8.6 dB，方向正确 |
| r2v | 至少 1 张参考图；可含参考视频、视频原声、独立音频和溢出图片 | 两图、图片加视频、第三张溢出图、独立音频均已有真实生成记录 |

两张图时，画布 Agent 可能自行选择 r2v 或 flf2v。要稳定得到目标模式，应在指令中明确“capability 传 r2v 或 flf2v”，并写清第一帧、最后一帧或参考图顺序。`ctl generate` 只负责触发和追踪，节点参数仍依赖画布当前状态。

| 素材类型 | 数量与大小上限 | 支持格式 |
| --- | --- | --- |
| 图片 | 最多 9 张，单张 16 MiB | png、jpeg、webp |
| 视频 | 最多 3 个，单个 50 MiB | mp4、quicktime、webm |
| 音频 | 最多 3 个，单个 15 MiB | mpeg、wav、mp4、aac、flac |

总素材最多 12 个；片段最短 2 秒、最长 15 秒，每类总时长上限 15 秒。`/upload/image` 请求体没有 64 KiB 限制：一个 64 KiB 常量属于 prompt 优化请求体，另一个属于上传响应读取上限，不能混淆。

## 协议承重墙：坏一个键就可能永远 running {#contracts}

以下约束来自真 app 与协议回归，不是建议。修改 `shim.py` 后必须跑契约测试并重新部署受管副本；远端 ComfyUI 升级时也要重新核对真实响应。[](source:design)

| 契约 | 必须满足 | 破坏后的典型现象 |
| --- | --- | --- |
| bootstrap | stdin 共 56 B：`H3B1`、u32BE generation、16 B instance、32 B secret | 主进程无法识别启动代次或会话 |
| attestation | 走 fd 3；长度前缀覆盖 payload 与 32 B HMAC；发完 `close(3)` | 卡在 spawned，不进入 ready |
| JSON 与 nodes | payload 键按指定顺序、紧凑序列化；nodes 按 UTF-8 字节升序且包含至少 28 个必需节点 | attestation 校验失败 |
| challenge | 200、空 body，Version、Generation、Instance、Proof 在响应头 | 握手后立即断连 |
| 请求签名 | shim 不验签，但转发前剥离 6 个 `X-LibTV-H3-*` 头；保持 HTTP/1.1 keep-alive 和正确 Content-Length | 上游拒绝或同一 socket 上的后续请求失败 |
| system stats | 对主进程呈现 `win32`、embedded Python、指定 Torch 和 CUDA 设备；只改必要字段 | 健康检查不通过 |
| history | 顶层、status、prompt、outputs 与产物项均符合原生结构；产物项恰好 `filename/subfolder/type` | `h3-observation-failed` 递增，任务一直 running |
| 上传响应 | 顶层仅 `name/subfolder/type`；可选 asset 只能含 6 个指定键，不完整就整体丢弃 | 提交即失败，尚未产生 running 任务 |

history 的 outputs 必须包含节点 `92`，允许键为 `92` 加图中 `LoadVideo` 等获准的额外输出节点。远端 0.49.3 会给产物项多带 `id`、`metadata`，所以 `_normalize_history()` 必须持续存在；r2v 的视频参考也可能产生额外 outputs，不能只清理 92。

产物回写还有四条文件系统不变量：

- 在返回 `/history` 前完成下载和落盘，否则主进程读到 completed 后会立即取文件。
- 临时文件建在 `outputs/` 之外，再用 `os.replace` 移入命名空间，避免目录中短暂出现第二个文件。
- 最终文件权限为 `0600`、`nlink == 1`，命名空间目录内恰好一个文件。
- 文件名、`subfolder`、operation、generation、prompt 和 graph digest 共同进入完成凭证，不能擅自改名。

模型名同样不能靠“智能优化”。LibTV graph 写死远端共享池中的权重文件名：fl2va int8 用于 t2v、i2v、flf2v，ref2va int8 用于 r2v；文本编码器、视频 VAE、音频 VAE 和对应 Turbo LoRA 也必须同名存在。远端有节点不等于权重已实装，缺文件通常表现为 `generation-failed`。

## 多实例选路：空闲优先，但亲和不能丢 {#routing}

ComfyUI 的 history、view、queue 和上传文件是实例本地的。只按显存把下一次请求换到另一台，可能导致进度、历史或产物找不到。`shim-routes.json` 用 prompts、clients、artifacts、assets、graphs、backfilled 等表保存绑定，权限为 `0600`，并在重启后恢复。[](source:design)

| 机制 | 实际行为 |
| --- | --- |
| 初始选路 | 提交前只读探测 `/queue` 与 `/system_stats`；running 加 pending 更少者优先，再比较 `vram_free`；探测缓存 2 秒 |
| WS 与 client | `/ws?clientId=...` 往往先于 `/prompt` 到达，因此 client 绑定也是选路起点 |
| prompt 与 history | prompt 固定回原实例；绑定丢失时并发查询三实例，重新找到包含该 promptId 的 history |
| view 与产物 | 按产物坐标直连；404 时才轮询其他实例，找到后重绑到真正持有文件的实例 |
| 上传 | fan-out 到三台；若上游撞名后静默改名，就判定该台没有所需素材并从候选剔除 |
| 同流同卡 | 用节点 class 集合和模型名生成权重签名，忽略提示词、seed、节点 id 与命名空间；热卡队列不超过 1 时优先复用 |
| 逃生阀 | 热卡排队超过 1 时让给空闲实例；`/ws` 也按 `last_sig` 使用同一偏好，避免覆盖 graph sticky |

`vram_free` 只是软信号，不是可用性地板。attempt #21 开始前，`:8001` 只有约 1.06 GB free，固定到该实例仍成功出片；结束后变为约 22.38 GB free。低空闲可能只是可换出的驻留权重，不能因此误剔可用显卡。

同流同卡的收益尚未量化。冷跑与热跑的墙钟差只有数秒，且样本很少、远端排队和视频大小都在变化，因此不能宣称 sticky 已经带来可证明的加速。

## 文件、台账与日志：先找对现场 {#paths}

LibTV 有两个容易混淆的数据根：受管运行树在 `~/Library/Application Support/LibTV/local-h3/`，项目缓存和 resources 在 `~/Library/Application Support/LibTV Data/`。Design 又使用自己的 `~/.hub/plugin-data/comfyui/`。[](source:research)[](source:design-spec)

| 位置 | 里面有什么、何时查看 |
| --- | --- |
| `local-h3/runtime/*/python_embeded/python.exe` | 不是真 Python 二进制，而是 shebang 加 `runtime/shim.py` 全文；版本目录必须动态发现 |
| `local-h3/state/tasks/<attemptId>.json` | attempt 的 phase、terminalReason、namespace、runtimeGeneration、deliveredAtMs 等权威台账 |
| `local-h3/outputs/<namespace>/` | 已回写的成片；每个命名空间最终只能有一个合规文件 |
| `local-h3/shim-upstream.json` | 可选上游 sidecar；支持三实例加 `vram_free`，也支持 `{"host":"...","port":8001}` 固定单台 |
| `runtime/shim.py` 的 `UPSTREAM_HOST` | 上游单一入口地址（公网口已关闭）；换地址改这里，三条线 import shim 一起跟上 |
| `local-h3/shim-routes.json` | 多实例亲和、素材归属和已回写记录；不要在真实任务运行时删除 |
| `LibTV/logs/h3-shim.log`、`h3-proxy.log`、`h3-shim.err.log` | shim 与 proxy 的 JSONL 事件、traceback；与主进程日志同目录 |
| `LibTV/logs/main*.log` | 主进程结构化事件；只看 `host.local-h3.*` 等白名单，避免业务网络噪声 |
| `LibTV Data/cache/.../projects/<pid>/resources/` | 通路 1 最终交付到项目的成片副本 |
| 项目 `comfy_out/` | 通路 2 的 `fetch_outputs` 产物；进入画布通常还需 `place_local_asset` |
| `/tmp/h3_probe/` | prompt、history、upload 等取证样本；可能含提示词，且 history 会被轮询覆盖 |

sidecar 只在 shim 启动时读取。修改上游配置后，必须在没有 running 任务时通过 `ctl down --shim` 让主进程重新 spawn；不要手工启动 shim。上游已收敛为单一入口（`ctl upstream set` 与 TUI `u` 已移除）；`ctl upstream status` 看现状，`ctl upstream sync-background` 只把 comfy-cli 的 `background` 键同步到当前可达实例，不动任何进程。

两套 LibTV 日志的原始时间戳都是 UTC 带 `Z`，`ctl.py` 显示本地时间。跨源排查和 `--since` 过滤应统一经过 epoch 转换，不能直接拿显示的本地时间与原始 `ts` 字符串比较。

## 日常使用：一切经 ctl.py {#operations}

先体检，再启动。`doctor`、`status`、`explain`、`snapshot` 和 `smoke` 都是只读入口；`start` 会补齐缺失的 proxy 与补丁副本，然后进入 TUI，不会杀 shim，也不会手工 spawn shim。

```bash
python3 ctl.py doctor                 # 锚点、副本、shim 漂移、proxy、background、远端与 running 任务
python3 ctl.py status                 # 动态发现 /tmp 副本、进程、端口、attempt、comfy job 与日志体积
python3 ctl.py start                  # 幂等补齐环境并进入 TUI；也可 --once 只看一次
python3 ctl.py explain --since 60m    # 事件流 × 台账 × 失效表，给出根因候选与证据
python3 ctl.py tail --src shim,proxy,main --since 30m --follow
python3 ctl.py snapshot --since 30m --json
```

首次构建或更新补丁时使用 `build`，不要直接复制 app bundle。只改 `shim.py` 后也用 `build` 部署受管副本；它会备份旧文件、写入 shebang 和单文件全文、检查 running 任务并在安全时重载。

```bash
python3 ctl.py build                  # 解包、补丁、重打包、复检、测试，并部署受管 shim
python3 ctl.py build --deploy --seed  # 显式覆盖选定运行副本；副本被 /tmp 清理时可重建
python3 ctl.py launch --wait 0        # 只启动已验证的补丁副本；主进程发现窗口约 180 秒
python3 ctl.py up                     # 常驻启动通路 2 的 8188/8189/8190 转发
python3 ctl.py down                   # 只停 proxy；只有显式 --shim 才允许重载 shim
python3 ctl.py install-service --force
python3 ctl.py upstream status         # 上游单一入口现状、通路 1/2/3 与 background 键
python3 ctl.py upstream sync-background [--dry-run|--json]
                                       # 把 comfy-cli background 指到当前可达实例（不重启进程）
```

`install-service --force` 会把 `proxy.py` 和 `shim.py` 同步到 `local-h3/proxy/`，再由 LaunchAgent 运行受管副本。不能直接让 launchd 执行仓库 `~/Documents` 下的脚本，否则 TCC 可能导致持续的 `Operation not permitted`。常驻进程也不要用普通 `nohup ... &`，应使用 `spawn_detached()`，避免 Shell 结束时进程组被回收。

写操作普遍支持 `--dry-run`，除 `start` 外还支持只输出计划的 `--json`。当前运行状态、实际参数和最新命令帮助优先于文档中的历史快照。

## 操作红线已经写进代码断言 {#guardrails}

@callout id=guardrail-warning level=warning title="违反这些规则可能中断真实任务或破坏运行环境"
| 不要从 `/Applications/LibTV.app` 启动。那份 asar 通常是原版，启动后会出现 `runtime-start-timeout`；只能运行动态发现且锚点完整的 `/tmp` 或 `/private/tmp` 补丁副本。 |
| 有 attempt 处于 running 时，不要 pkill shim、部署 asar、回滚或清理受管目录，否则可能留下 `H3_INTERRUPTED` 或 `runtime-crashed`。 |
| 不要手工 spawn `python_embeded/python.exe`。只有 LibTV 主进程可以代次递增地启动它；手工实例会争用同一个 `local-h3`。 |
| 不要调用远端的 `launch_comfyui`、`stop_comfyui` 或 `restart_comfyui`。对远端只做只读 `/system_stats`、`/queue` 等必要探测。 |
| 不要在仓库目录复制 1 GB 的 app bundle。macOS“App 管理”和 TCC 会导致复制失败；运行副本放在 `/tmp`，仓库只保存源、补丁和文档。 |

另外，产物 sha 与正在运行的副本不一致时，`build` 只提示，不会自动覆盖。运行副本里可能有一次性 `[H3DBG]` 探针；显式 `--deploy` 才会用可复现产物替换它。未获明确授权，不应重启运行中的托管环境、删除文件或执行 Git commit、push。

## 排障：先让 explain 对齐事件与台账 {#troubleshooting}

`explain` 会剔除没有合法 `host_spawned` start 的孤儿 shim 事件。手工或测试进程留下的 400、回写和心跳不能冒充生产证据；同源的 observation failure 与 runtime crash 也不应被拆成两个故障。[](source:design)

| 现象 | 优先原因与处理 |
| --- | --- |
| observation failure 持续增加，任务一直 running | 检查 history 是否多带 `id`、`metadata`，以及 `history.normalized` 的 `dropped_keys`；不要先怀疑 GPU |
| 只在收尾出现一次 `failures:1`，随后仍 succeeded、delivered | 可能是完成轮询内联下载产物超过主进程单次超时；若没有 observation abandoned，不宜直接判为契约破坏 |
| 卡在 spawned，有 attestation.built 但没有 sent | 检查 fd 3、长度前缀、JSON 键序和 nodes 排序；traceback 看 `h3-shim.err.log` |
| challenge 后立刻断连 | 检查响应是否空 body、凭证是否在 header、keep-alive 与 Content-Length 是否正确 |
| 上传后提交即失败，没有 running 任务 | 检查上传顶层键和 `asset.preview_url` 等非法字段；对照 `upload.normalized` |
| 受管目录有文件，画布却没有资产 | 检查 0600、nlink、目录唯一文件和 delivery；不要通过改名绕过凭证 |
| generation-failed，且远端没有有效执行 | 对照实际 prompt 中的模型名、节点和远端权重；缺权重不会被本地 ready 掩盖 |
| 8188 没有监听，models 族失败 | 通路 2 的 `proxy.py` 未运行或服务副本漂移；执行 `doctor`，再用 `up` 或 `install-service --force` |
| 服务反复 spawn scheduled，退出码 2 | 检查 LaunchAgent 是否指向仓库路径；改用 `local-h3/proxy/` 受管副本 |

`h3-runtime-vram-headroom-skipped {reason:"missing"}` 在 macOS 上是已知无害 WARN。主进程只在 Windows 探测本机 NVIDIA 显存，因此这里必然没有 headroom 数据；它与 shim 改写远端 `/system_stats` 无关，也不阻止启动。

## 验收：generate 触发，smoke 判定 {#acceptance}

真正的成功不是“接口回过 200”，也不只是台账 `phase=succeeded`。`ctl smoke` 会检查事件链、终态、交付、prompt 关联、产物不变量、sha 和项目 resources 中的同字节副本；它只读，不驱动 GUI。

```bash
python3 ctl.py generate --prompt "用本地 H3 视频生成：一只橘猫在雨夜街道慢步"
python3 ctl.py smoke --since 4h
python3 ctl.py smoke --attempt 23 --json
```

`generate` 会通过辅助功能枚举窗口，使用剪贴板保留 @ 引用，再聚焦输入框并按 Return。提示词必须包含当前 `GENERATE_TOKEN`，其值为 `本地 H3 视频`；提交后按台账 ordinal 而不是时间戳识别新 attempt。没有辅助功能授权、没有补丁副本或已有 running 任务时，它会在提交前拒绝。

- [ ] 启动链存在归属正确的 start、bootstrap、nodes.fetched、attestation.built 和 attestation.sent。
- [ ] 生成链存在 prompt.submitted、history.normalized、output.backfilled，且事件属于本次 attempt 跨度。
- [ ] 台账最终 succeeded、terminalReason 为 published，并且 deliveredAtMs 已写入。
- [ ] 产物为 0600、nlink 等于 1、命名空间内唯一，文件名和目录名符合记录。
- [ ] 产物大小与 sha256 前 8 位匹配 backfilled 事件，完整 sha 与项目 resources 副本一致。
- [ ] 心跳中的 backfilled 至少为 1；刚完成时可等过一个约 30 秒心跳周期再复跑 smoke。
- [ ] 没有持续 observation failure、observation abandoned、runtime crashed、prompt rejected 或上游错误。

当前 smoke 仍把任何主进程 `h3-observation-failed` 计入失败，包括已确认可能无害的收尾单次超时。因此它出现 FAIL 时，要结合 failures 次数、是否 abandoned 和最终交付状态判断；这条口径尚未拍板放宽。

## 真实台账说明了什么 {#evidence}

#16–#23 八次后续真实任务全部 succeeded、published、delivered。下表跨度从创建到交付落账，包含交付等待，不是纯推理性能测试；sha 只显示前 8 位。[](source:research)

| attempt | 选路与跨度 | 产物大小、sha 与回流 |
| --- | --- | --- |
| #16 | 单实例 :8000；2m36s | 2,504,569 B；`af644755` |
| #17 | 单实例 :8000；2m36s | 4,654,127 B；`bb0d6476`；`视频_8.mp4` |
| #18 | 单实例 :8000；2m38s | 3,399,532 B；`77a2b582`；`视频_9.mp4` |
| #19 | 三实例 vram_free → :8000；2m41s | 3,517,569 B；`8d8ac81b`；`视频_10.mp4` |
| #20 | 同一 shim 连续任务 → :8000；3m47s | 8,487,929 B；`50c5877a`；`视频_11.mp4` |
| #21 | fixed 钉死 :8001；2m41s | 4,011,519 B；`ec2db13f`；`视频_12.mp4` |
| #22 | WS 选路 → :8001；2m56s | 4,400,855 B；`dc5b1d10`；`视频_13.mp4` |
| #23 | graph sticky → :8001；2m47s | 4,168,601 B；`d241bede`；`视频_14.mp4` |

早期四种 capability 另有独立成功记录，不能与 #16–#23 按编号一一对应。手动节点 t2v、手动 r2v、同一节点的 Turbo 与 Standard r2v 也已走通；其中 Standard 去掉 Turbo LoRA，采样步数改为 20。功能证据不构成性能基准。

GUI 并发仍受 LibTV 限制：一个 attempt 在飞时，原“发送”按钮变成“处理中”，没有第二个提交入口。`--allow-parallel` 只放宽我方的 running 检查，不能改变产品 UI。我方的两个并发 attempt 隔离、八个 handler 并发轮询只回写一次等能力，已由假上游测试覆盖。

## 通路 2：Agent 的 35 个工具怎样到达远端 {#comfy-mcp}

comfy-mcp v0.2.0 的每个工具基本都是 `_run_comfy(...)` 对 comfy-cli 1.12.0 的包装，自身不实现 HTTP。插件 HOME 被重定向到 Canda 的插件数据目录，所以配置应改插件专用的 `config.ini`，不是任意系统级 comfy 配置。[](source:research)

| 任务 | 工具族与注意事项 |
| --- | --- |
| 提交与作业 | `run_workflow`、`job_status`、`watch_job`、`cancel_job`、`fetch_outputs`、`get_execution_error` |
| 参数与校验 | `list_workflow_slots`、`set_workflow_slot`、`vary_workflow`、`validate_workflow` |
| 模板 | `search_templates`、`get_template`、`fetch_template`；内置约 558 条官方模板 |
| 节点与模型 | `search_nodes`、`get_node`、`nodes_*`、`search_models`、`check_models`；models 族经 8188 |
| 实例与队列 | `server_info`、`get_queue`、`get_logs`；不要使用 launch、stop、restart 操作远端 |

`run`、`jobs`、`workflow`、`templates` 等族读取：

```ini
background = (10.203.3.52, 8000, 1)
```

第三项 pid=1 在 macOS 上恒存活，因此 background 键不会因进程检查被清除；远端服务是否可用仍由 HTTP 检查决定。models 族不读这个键，而是硬编码回落 `127.0.0.1:8188`，所以 `proxy.py --multi` 同时映射 8188、8189、8190 到 8000、8001、8002，HTTP 与 WebSocket 均可通过。

@sequence id=comfy-mcp-flow title="通路 2：同一个 local 目标的两种解析"
| actor agent | Canda Agent · comfy-mcp | frontend |
| actor cli | comfy-cli 1.12.0 | backend |
| actor proxy | proxy.py --multi | security |
| actor upstream | 远端实例 :8000–8002 | cloud |
| actor out | 项目 comfy_out | database |
| agent | cli | 35 个工具，每个只是 _run_comfy(...) |
| cli | upstream | run 与 jobs 族：读 background 键 | emphasis |
| upstream | cli | job completed | return |
| cli | out | fetch_outputs 写 comfy_out/jobId_NNN.ext | emphasis |
| agent | cli | search_models 与 check_models |
| cli | proxy | models 族：硬回落 127.0.0.1:8188 | emphasis |
| proxy | upstream | 纯 TCP 1:1 → 8000 / 8001 / 8002 |
| upstream | proxy | 模型清单与 /object_info | return |
| proxy | cli | 原样透传，不改远端 /system_stats | return |

workflow 有两个来源：画布导出的 UI workflow，或 comfy-cli 模板库。远端 `/object_info` 有节点只说明代码存在；提交前还要确认 loader 中的权重文件实装。`comfy model download` 主要写本机文件系统，给远端共享池加模型应放到 Windows 宿主的共享模型目录，并按要求校验。

## Design 第三线：18188 与自己的信任链 {#design}

MiniMax Design 4.0.24 没有 comfy-cli，也不使用 8188 方案。它的插件固定访问 `127.0.0.1:18188`；`design_proxy.py` 除改写 `/system_stats` 的 `system.argv` 中 `--base-directory` 和必要端口信息外，HTTP、WS、graph、history、view 基本透传，并处理 CORS、PNA 和跨站请求头。[](source:design-spec)[](source:design-research)

| 维度 | LibTV 本机 H3 | MiniMax Design |
| --- | --- | --- |
| 本地状态根 | `~/Library/Application Support/LibTV/local-h3/` | `~/.hub/plugin-data/comfyui/` |
| 身份与门禁 | 11 处主进程补丁、Web 平台 chunk、desktop-entry 摘要、HMAC Guardian | `current.json`、`.ready`、`backend-state.json`、`managedBy` 与 argv 归属检查 |
| 协议改写 | attestation、challenge、签名头、stats、history、upload、产物回写 | 主要是 stats argv、CORS/PNA、路由亲和与缓存 |
| 模板与依赖 | 直接使用 LibTV 编译的 H3 graph 和远端同名权重 | 独立维护 28 个官方 template 映射及本地桌面依赖 marker |
| 当前生成验证 | t2v、i2v、r2v、flf2v 与混合参考均已真跑 | 一次 T2V internal direct run 成功；画布箭头 `/run` 仍未闭环 |

Design 的安装目录由官方 bundle 的 version、buildId、target 哈希计算，不能把目录硬编码成版本号。已有真实安装缺 `.ready` 或版本漂移时，工具会拒绝接管。`design-down` 只停止我方 proxy 并恢复或删除自己的 backend state；`--purge-state` 也只删除带 `managedBy=libtv-local-proxy` 的状态，始终保留 `userdata/`。

```bash
python3 ctl.py design-up
python3 ctl.py design-status --json
python3 ctl.py design-models status-all --json
python3 ctl.py design-down
```

Design proxy 将 client、prompt、file、name 亲和与轮询位置持久化到 `router-routes.json`。上游列表变化会使旧映射失效；当前承诺边界是单 Design 编辑器、单 client，不聚合 `/queue`，也不复制上传到多台。

## 28 个模板全 ready，不等于 28 条都能生成 {#design-models}

`design-models` 管理 28 个官方变体：15 个 H3 视频图、12 个图片图和 1 个 Music 3 音频图。`enable-all` 会先完成全部派生、哈希和冲突预检，再写入；`disable-all` 只删除本实现拥有的映射，保留工作流文件。[](source:design-spec)

| 检查层 | 已达到的状态 | 不能推出的结论 |
| --- | --- | --- |
| 模板安装 | 28/28 mapped、mappingValid、graphMatches、installed、selectable | 不代表远端权重齐全，也不代表已经采样 |
| 桌面依赖 | 26 个唯一依赖补齐合法最小 safetensors marker，missing=0 | marker 只通过本地存在性与完整性预检，不含真实扩散权重 |
| fal LoRA | 真实文件 131,229,656 B，sha256 `acc52960…b787e`，远端三台与 Mac 均识别 | 三种 LoRA 图尚未完成真实采样 |
| 远端权重 | 新增 13 项中最终 7 项在三台具备全部 loader 模型 | 剩余 6 个 BF16 图片变体仍缺 5 个文件，约 129.93 GiB |

H3 视频派生会替换 subgraph 中唯一的 UNET、CLIP loader，使 BF16 名称对应到远端已有的 int8、NVFP4 文件；图片和音频图的官方 loader 名已匹配，因此原样保留。`graph_sha256` 是派生图哈希，`source_sha256` 是注册要求的官方 raw template 哈希，两者不能混用。

桌面预检目录默认在 `<data-dir>/h3-preflight-models/`，并加入 `model-paths.json`。`preflight-disable` 只删除带本实现 marker 的文件，同名真实文件会保留，也不会修改 activeDirectory。仅把真实 LoRA 放到远端还不够，桌面 gateway 扫描的是 Mac 本地注册根。

一次经明确授权的 T2V internal direct run 已跑通：请求只产生一次远端 `POST /prompt`，落到 `:8001`，约 105 秒后成功；随后经 `/view` 下载 1,768,248 B 的 MP4，并在 v3 画布物化视频节点。该结果证明 direct run 全链，不证明 I2V、R2V、LoRA、图片、音频或普通画布箭头均已验证。

## Design 画布 `/run` 仍是 reopened 悬案 {#design-open}

普通画布卡片曾两次返回 HTTP 200、`delivered=true`，但约 90 秒后都报等待 ComfyUI 排队超时；18188 没有新 `/prompt`，远端 queue/history 也没有任务。因此可以排除“已经排队，只是 requestId 关联错误”。[](source:design-research)

后续复验又观察到：编辑器可能在 gateway 已报 loaded 超时后延迟挂载并回 ack；一次点击先遇到 `CANVAS_V3_REVISION_CONFLICT`，重载后的干净点击成功提交 `generation.start`，但在 `backend.begin` 因 18188 就绪探测失败而终止，仍未到达 workflow `/run` 或 `/prompt`。

当前应采用文档顶部的最终口径：

- “v3 完全不消费 `pluginOpenRequest`”已从 CONFIRMED 降级为 INCONCLUSIVE，不能再当作已证实根因。
- 请求体只有 `{"target":"new"}`，没有 session id 时会广播给所有 OPEN WS client；“未定向”已确认，但是否投到隐藏或陈旧 renderer 仍未确定。
- 写入另一张 canvas 文档已基本排除；gateway 等待条件错配也因没有 ack 和 `/prompt` 而排除。
- 一次失败的直接原因是 gateway 的 `/system_stats` 探测只等约 10 秒，随后调用启动脚本；脚本发现 18188 已被我方 proxy 占用并报错。

针对 stats 慢和上游抖动，Design 已加入就绪缓存：成功响应缓存 5 秒，过期后立即返回旧体并单飞刷新；冷启动并发探测三台，总等待预算 8 秒；缓存原子持久化，重启后可复用。`design-up` 也改为独立会话启动。缓存部署后 stats 曾约 0.012 秒返回，但尚未再次点击画布箭头，所以 `/run`、ack、`/prompt` 仍待一次性授权复测。

## 演进状态：不要把已收口事项当待办 {#evolution}

§11 的标记在演进章节表示完成度：✅ 已收口，⚠️ 已落地但受外部限制，🔶 仍可做。下表按这个口径阅读。[](source:design)

| 状态 | 事项 |
| --- |
| ✅ 已收口 | 多实例选路与亲和、四种输入 capability、版本漂移判定与构建流水线、三项核心契约回归、统一入口与可观测层 |
| ⚠️ 受外部限制 | GUI 多 attempt 并发被 LibTV“处理中”按钮串行化；调试落盘隐患已修但显式开关未做；full 档位与 Turbo 组合仍受权重和实测限制 |
| 🔶 可继续做 | 条件触发时伪造 `runtime.json`；流式 `/view` 回写；节点列表缓存、未提交请求的跨实例重试与 handler 韧性；更新后自动重放补丁 |
| 尚未覆盖 | 通路 2 的独立 smoke、Design 多 client 与 queue 聚合、I2V/R2V/LoRA 和新增图片音频的真实采样、full 档 24 GB 显存可行性 |

full 档位需要 BF16 全量权重，其中 fl2va BF16 为 66 GB 级；24 GB 显存能否运行不能提前承诺。Turbo 开关不会改变 UNET 模型文件名，它控制是否挂载 LoRA 以及采样步数。远端升级后，最需要重新核验的仍是 history、upload 和节点响应形状。

调试目录目前默认开启，会把 prompt graph 与 history 写到 `/tmp/h3_probe`，其中可能含用户提示词。后续应改为 sidecar 显式开关并默认关闭；在那之前，分享日志或临时目录前应自行检查敏感内容。

## 仍需拍板的事项与文档导航 {#open-questions}

| 未决项 | 当前建议或保留条件 |
| --- | --- |
| 是否代理 LibTV 云 API | 尚未调研；建议另立一条线，不并入当前 H3 与 comfy-mcp 架构 |
| outputs 历史产物如何清理 | 可按已 published、非最新 3 个、项目副本同 sha 等条件做 `ctl prune-outputs`；中断证据与台账保留，磁盘不紧张时也可继续手工处理 |
| 单次收尾 observation failure 的 smoke 口径 | 仅在 failures 为 1、无 abandoned 且最终 succeeded/delivered 时降为 WARN；拍板前 smoke 仍可能判 FAIL |
| Design `/run` 会话绑定 | 等缓存后的干净箭头复测；若仍断链，再验证 v3/workspace 适配层的定向打开与 iframe request 编码 |

需要追溯细节时，按问题回到原始文档：

- 协议字段、补丁表、运维命令、测试覆盖和演进状态：`docs/LibTV-DESIGN.md`。
- 逆向过程、选择器与 Web 完整性、混合参考、逐次 attempt 台账：`docs/LibTV-RESEARCH.md`。
- Design 的稳定规格、28 模板、状态快照和测试缺口：`docs/MINIMAX-DESIGN.md`。
- Design 的取证、请求号、权重清单和 `/run` 调试全文：`docs/MINIMAX-DESIGN-RESEARCH.md`。

日常判断顺序可以收敛为一句话：先用 `doctor` 看环境，再用 `explain` 找证据，最后用 `generate` 与 `smoke` 完成一次可复现的验收。文档记录的是 2026-12-28 的已验证状态，进程、副本和漂移以当前命令输出为准。
