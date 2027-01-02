#!/usr/bin/env python3
"""LibTV 本地代理的统一入口（CLI 内核；TUI 只是它的一层薄壳）。

只读（不改任何东西）：

    doctor / status   体检与现场：补丁存活、产物 vs 正在跑的副本、proxy 是否在听、
                      comfy-cli background 键、远端 3 实例健康、是否有 running 任务
    tail / explain    事件流合流读取，以及「事件流 × 台账 × 失效表 → 根因候选」
    snapshot / tui    上面这些之上的薄壳：三盏灯 + Design 18188 + 远端 + 台账 + 合流时间线 + 钻取
                      （snapshot 非 TTY 可管道 / --json；tui 是 curses 实时版。有 ERR 则 exit 1）
    smoke      真跑一次之后的判定（§9）：契约事件链齐全、两侧失败码缺席、台账终态、
               产物不变量（0600/nlink==1/目录内唯一/sha 与事件一致）、成片回流到项目 resources；
               只读，不生成任务 —— 任务由下面的 generate（或人）点出来（有 FAIL 则 exit 1）

写操作（都支持 --dry-run 先打印将执行的命令、--json 给 TUI/CI 消费）：

    generate   §9 的「可重放的生成」：经 AppleScript（辅助功能）在补丁副本的画布里找到
               Agent 输入框（描述含「输入 @ 引用节点」+ 已启用的「发送」），粘贴提示词后按 Return。
               提交后按台账 ordinal 追这次 attempt 到终态，判定仍交给 smoke；
               只点 GUI —— 不 spawn shim、不碰远端 launch/stop、不改 workflow。
               提示词里缺「本地 H3 视频」令牌就拒绝提交（避免误走云端积分链路）
    build      ./patch/build.sh，跑完强制 verify_patch 复检；产物 sha ≠ 正在跑的副本时，
               只有再给 --deploy 才覆盖副本
    up         起 proxy.py --multi（通路 2 的必经件）；按端口确认，不信 pid 文件；
               绝不在这里起 shim（shim 只能由 LibTV 主进程 spawn）
    upstream   看/改偏好链路 + 同步 background（10.203.3.52 / 121.17.49.99 是同一批实例的两条物理链路，
               业务上不区分：三条线按实例可达性自动回退，无需 VPN 或手切档案）；
               `upstream set lan|wan` 写偏好并重启三条线（需 0 running），
               `upstream sync-background` 只把 comfy-cli background 指到当前可达实例
    start     一键启动：通路 2 端口齐了就跳过、补丁副本在跑就跳过，然后直接进 TUI；
               幂等，不 pkill、不 spawn shim、不碰 /Applications；--once 只打一屏
    install-service / uninstall-service
               把 proxy 装成 LaunchAgent（RunAtLoad + KeepAlive，开机自启、崩了自动拉）；
               装之前必须先停手工起的 proxy，否则服务绑不上端口会被 KeepAlive 反复重启
    launch     只 open 动态发现的补丁副本；/Applications/LibTV.app 一律拒绝（那是原版）
    down       只停 proxy；pkill shim 需要显式 --shim，且 0 running 才放行
    rollback   把 vendor/app.asar.orig 拷回补丁副本（副本内回原版）；
               清受管安装树 local-h3/ 需要 --purge + 非空 --i-know-what-im-doing
    design-up / design-down / design-status
               MiniMax Design L1：18188 反代与 ~/.hub 安装态；独立于 LibTV 两条通路
    design-models status-all / enable-all / disable-all / preflight-enable / preflight-disable
               全部 28 个官方视频/图片/音频模板的可逆派生图、featured installs 与桌面模型预检；
               不提交生成

安全边界（§8.6 末段，每条在代码里都有断言，不靠人记住）：
绝不从 /Applications 启动；有 running 任务时拒绝 pkill shim / 拒绝重部署；
绝不手动 spawn shim；绝不碰远端 launch_comfyui/stop_comfyui；
产物 sha ≠ 运行副本 → 先提示再 --deploy。
"""
from __future__ import annotations

import argparse
import calendar
import glob
import hashlib
import json
import os
import plistlib
import re
import shlex
import shutil
import socket
import subprocess
import sys
import threading
import time
import unicodedata
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor

ROOT = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(ROOT, "runtime"))
import design_proxy  # noqa: E402
import shim  # noqa: E402  偏好链路档案与双链路自动解析的唯一事实源（三条线同一份）
VP = os.path.join(ROOT, "patch", "verify_patch.py")

APP_DIR = os.path.expanduser("~/Library/Application Support/LibTV")
MANAGED = os.path.join(APP_DIR, "local-h3")
TASKS = os.path.join(MANAGED, "state", "tasks")
VENDOR_ASAR = os.path.join(ROOT, "vendor", "app.asar.orig")
BUILD_ASAR = os.path.join(ROOT, "build", "app.asar.patched")
VENDOR_ASAR2 = "/Applications/LibTV.app/Contents/Resources/app.asar"
SHIM_SRC = os.path.join(ROOT, "runtime", "shim.py")
PROXY_SRC = os.path.join(ROOT, "runtime", "proxy.py")
DESIGN_PROXY_SRC = os.path.join(ROOT, "runtime", "design_proxy.py")
BUILD_SH = os.path.join(ROOT, "patch", "build.sh")
INSTALLER = os.path.join(MANAGED, "installer", "installer.exe")
# 受管 runtime 目录名带 releaseId（h3-managed-v1-20260928）→ 升级会改名，必须 glob
MANAGED_EXE = os.path.join(MANAGED, "runtime", "*", "python_embeded", "python.exe")
# 我方唯一要长期持有的进程（proxy）在这里留 pid 文件，只为 status 显示；
# 起停的判定一律按端口（见 do_up），pid 文件过期不会误判
PIDS_DIR = os.path.expanduser("~/Library/Application Support/LibTV/pids")

COMFY_CLI_HOME = os.path.expanduser(
    "~/Library/Application Support/LibTV Data/canda/data/plugins/public/comfyui/home"
    "/Library/Application Support/comfy-cli")
LISTEN_PORTS = [8188, 8189, 8190]
TERMINAL = {"succeeded", "failed", "cancelled", "interrupted", "canceled"}

OK, WARN, ERR, INFO = "OK", "WARN", "ERR", "INFO"


def gpu_line(u: dict) -> str:
    return "  ".join(f"{g['vram_free_gb']}/{g['vram_total_gb']} GB free" for g in u["gpus"]) or "无 cuda 设备"


def sha(path: str) -> str | None:
    if not os.path.isfile(path):
        return None
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for blk in iter(lambda: fh.read(1 << 20), b""):
            h.update(blk)
    return h.hexdigest()


def port_open(port: int, host: str = "127.0.0.1", timeout: float = 1.0) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def system_stats(host: str, port: int, timeout: float = 4.0) -> dict:
    try:
        with urllib.request.urlopen(f"http://{host}:{port}/system_stats", timeout=timeout) as r:
            data = json.loads(r.read())
    except Exception as exc:                                   # noqa: BLE001 - 体检不该因单个上游崩
        return {"host": host, "port": port, "up": False, "error": str(exc)}
    sysd = (data.get("system") or {})
    gpus = []
    for g in (data.get("devices") or []):
        if str(g.get("type", "")).startswith("cuda"):
            total = (g.get("vram_total") or 0) / 2**30
            free = (g.get("vram_free") or 0) / 2**30
            gpus.append({"name": g.get("name"), "vram_free_gb": round(free, 1),
                         "vram_total_gb": round(total, 1)})
    return {"host": host, "port": port, "up": True,
            "version": sysd.get("comfyui_version"), "os": sysd.get("os"), "gpus": gpus}


def bundles() -> list[dict]:
    """发现 /tmp 下所有打过补丁的 bundle 副本，并标出哪个正在跑。

    这一步必须动态：副本名会变（P → M/N/O…），而且可能多个并存，
    硬编码 /tmp/LibTV-P.app 会把体检指向一个已经没人用的副本。
    """
    out = []
    # /tmp 是指向 /private/tmp 的符号链接：两种写法都要 realpath，否则同一副本会被数两遍
    cands = {os.path.realpath(p)
             for p in glob.glob("/tmp/LibTV-*.app") + glob.glob("/private/tmp/LibTV-*.app")}
    for d in sorted(cands):
        asar = os.path.join(d, "Contents/Resources/app.asar")
        if not os.path.isfile(asar):
            continue
        out.append({"path": d, "asar": asar, "sha": sha(asar),
                    "mtime": int(os.path.getmtime(asar)),
                    "pids": pgrep(re.escape(d) + r"/Contents/MacOS/LibTV")})
    out.sort(key=lambda b: b["mtime"], reverse=True)
    return out


def active_bundle(bs: list[dict] | None = None) -> dict | None:
    """承载补丁的副本：正在跑的那个优先，否则最新 asar 的那个（副本名会漂，不能硬编码）。"""
    bs = bundles() if bs is None else bs
    return next((b for b in bs if b["pids"]), None) or (bs[0] if bs else None)


def anchors_report(targets: list[str]) -> dict:
    """复用 patch/verify_patch.py --json，锚点判定只有一处定义。"""
    cmd = [sys.executable, VP, "--json", "--only", "asar"]
    for t in targets:
        cmd += ["--asar", t]
    try:
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=180)
        return json.loads(out.stdout) if out.stdout.strip() else {"error": out.stderr.strip()[:200]}
    except Exception as exc:                                   # noqa: BLE001
        return {"error": str(exc)}


# 缓存旁路：模块级缓存让 TUI 不必每 10 s 重付 verify_patch、远端探测和日志解析，
# 但同一个进程里重复跑 doctor（测试、门禁、脚本连调）会互相吃到对方的结果，
# 真漂移就被藏起来 —— 那正是缓存唯一能造成的危害。H3_CTL_NO_CACHE=1 或 --no-cache 一律绕过。
_NO_CACHE = False


def no_cache() -> bool:
    return _NO_CACHE or str(os.environ.get("H3_CTL_NO_CACHE", "")).strip().lower() \
        in ("1", "true", "yes", "on")


# 一次锚点判定要 spawn verify_patch 并扫 6 个 asar（实测 0.6–2.7 s），可它只在 LibTV 升级
# 或我方重部署时才会变。TUI 每 10 s 体检一次没必要反复付这笔钱，所以按「被检内容有没有变」
# 缓存：asar 的 path+sha、工作区 shim.py 与受管 python.exe 的 mtime 进指纹，没变就沿用上次
# 判定；另有 ANCHOR_TTL 兜底（手改受管副本这类契约外动作不会改上面任何一项）。
ANCHOR_TTL = 300.0
_ANCHOR_CACHE: dict = {"key": None, "ts": 0.0, "rows": []}


def _stamp(path: str) -> tuple:
    try:
        st = os.stat(path)
        return (path, int(st.st_mtime_ns), st.st_size)
    except OSError:
        return (path, 0, 0)


def _anchor_key(bs: list[dict]) -> tuple:
    return (tuple(sorted([(b["asar"], b["sha"] or "") for b in bs]
                         + [(BUILD_ASAR, sha(BUILD_ASAR) or ""),
                            (VENDOR_ASAR2, sha(VENDOR_ASAR2) or "")])),
            tuple(sorted(_stamp(p) for p in glob.glob(MANAGED_EXE))), _stamp(SHIM_SRC))


def _anchor_rows(ar: dict, bs: list[dict]) -> list[dict]:
    """verify_patch 的输出 → 体检行（锚点漂移 + 受管 shim 是否与工作区一致）。"""
    rows: list[dict] = []

    def add(name: str, level: str, detail: str, hint: str = ""):
        rows.append({"name": name, "level": level, "detail": detail, "hint": hint})

    labels = {BUILD_ASAR: "仓库产物 build/app.asar.patched", VENDOR_ASAR2: "已安装原版 /Applications"}
    for b in bs:
        labels[b["asar"]] = f"副本 {os.path.basename(b['path'])}" + ("（正在跑）" if b["pids"] else "")

    if "targets" not in ar:
        add("补丁锚点", ERR, f"verify_patch 无法运行：{ar.get('error')}")
        return rows

    for target, blob in ar["targets"].items():
        # verify_patch 把「受管 python.exe」锚点附加到每个目标上；那一条由下面单独判，
        # 否则同一个 DRIFT 会在每个 asar 目标后重复报 6 次（假故障）
        st = {k: v for k, v in blob["anchors"].items() if not k.startswith("受管 python.exe")}
        bad = [k for k, v in st.items() if v in ("DRIFT", "AMBIGUOUS", "MISSING-FILE")]
        patched = sum(1 for v in st.values() if v == "PATCHED")
        name = labels.get(target, target)
        if bad:
            add(f"补丁锚点 :: {name}", ERR, f"漂移 {bad}",
                "改 patch/patch_asar.py 的锚点（LibTV-DESIGN.md §6）")
        elif patched == 0:
            add(f"补丁锚点 :: {name}", INFO, "全部为原版形态（这里本就不该有补丁）")
        else:
            add(f"补丁锚点 :: {name}", INFO, f"{len(st)} 项判定，其中 PATCHED={patched}")

    shim_label = [v for blob in ar["targets"].values()
                  for k, v in blob["anchors"].items() if k.startswith("受管 python.exe")]
    if shim_label:
        bad = [s for s in shim_label if s != "OK"]
        add("受管 shim == runtime/shim.py", ERR if bad else OK,
            "部署副本与工作区一致" if not bad else f"部署副本过期 {set(bad)}",
            "python3 ctl.py build（部署 shim + 复检；有 running 任务时它会拒绝）" if bad else "")
    return rows


def anchor_checks(bs: list[dict], force: bool = False) -> list[dict]:
    """带缓存的锚点判定；`force`（CLI doctor、TUI 按 r）永远重跑。"""
    key = _anchor_key(bs)
    now = time.monotonic()
    c = _ANCHOR_CACHE
    if not (force or no_cache()) and c["rows"] and c["key"] == key and now - c["ts"] <= ANCHOR_TTL:
        return [dict(r, cached_s=round(now - c["ts"], 1)) for r in c["rows"]]
    rows = _anchor_rows(anchors_report([b["asar"] for b in bs] + [BUILD_ASAR, VENDOR_ASAR2]), bs)
    if not any(r["name"] == "补丁锚点" for r in rows):   # verify_patch 跑挂了别把错误态缓存住
        c.update(key=key, ts=now, rows=[dict(r) for r in rows])
    return rows


# 远端只读探测（rule 4：只读 /system_stats）。不可达时每次探测都要撞满 timeout（4 s），
# 三台并行 = 每个体检周期白付 4 s，连着几个周期就是「数据显示得很慢」的主因；
# 所以失败后退避（5→10→20→40→60 s），成功即清零。退避期间沿用上次失败行并注明重试时间。
# 成功之后同样有复用窗口（REMOTE_TTL）：显存与版本的变化以分钟计，而 TUI 把刷新间隔调小之后，
# 没有它就是把每个 tick 放大成三路远端请求 —— 「探测必须带 TTL」这条约定对体检一样成立。
REMOTE_BACKOFF = (5.0, 10.0, 20.0, 40.0, 60.0)
REMOTE_TTL = 30.0
_REMOTE_CACHE: dict = {"rows": {}, "fail": {}, "until": {}, "last": {}, "profile": ""}
PROFILE_LABEL = {"lan": "局域网口", "wan": "公网口", "pinned": "sidecar 钉死",
                 "auto": "双链路自动"}


def upstream_state() -> dict:
    """当前上游集群 → {"profile", "cluster", "path", "label"}。

    10.203.3.52 / 121.17.49.99 是同一批实例的两条物理链路，业务上不区分：
    shim.resolve_cluster() 按实例可达性挑当前链路（TTL 缓存 + 滞回），
    三条线（shim / proxy / design_proxy）共用同一套解析，体检与进程所用必然一致。
    """
    name, cluster = shim.read_upstream_profile()
    resolved = shim.resolve_cluster()
    return {"profile": name, "label": PROFILE_LABEL.get(name, name),
            "cluster": resolved, "path": shim.PROFILE_CONFIG,
            "preferred": name, "preferred_cluster": cluster}


def upstream_cluster() -> list[tuple[str, int]]:
    return upstream_state()["cluster"]


def expected_background() -> tuple[str, int]:
    """comfy-cli 的 background 键指向一个当前可达实例（不再钉死单个可能失联的 8000）。"""
    cs = upstream_cluster()
    for host, port in shim.resolve_cluster():
        if port_open(port, host, timeout=1.0):
            return host, port
    return cs[0]


def remote_probe(timeout: float = 4.0, force: bool = False) -> list[dict]:
    c = _REMOTE_CACHE
    force = force or no_cache()
    state = upstream_state()
    now = time.monotonic()      # 链路解析本身可能要拨号，TTL 从探完之后起算
    key = tuple(state["cluster"])
    if c["profile"] != key:                 # 链路解析变了：旧实例的成败与新地址无关
        c.update(rows={}, fail={}, until={}, last={})
        c["profile"] = key
    rows, todo = {}, []
    for host, port in state["cluster"]:
        prev = c["rows"].get(port)
        if not force and prev is not None and now < c["until"].get(port, 0.0):
            row = dict(prev)
            row["cached_s"] = round(now - c["last"].get(port, now), 1)
            if not prev.get("up"):                   # 只有失败才谈「多久之后重试」
                row["retry_in"] = round(c["until"].get(port, now) - now, 1)
            rows[port] = row
        else:
            todo.append((host, port))
    if todo:
        with ThreadPoolExecutor(max_workers=3) as ex:
            for r in ex.map(lambda hp: system_stats(hp[0], hp[1], timeout=timeout), todo):
                port = r["port"]
                rows[port] = r
                c["rows"][port], c["last"][port] = dict(r), now
                if r["up"]:
                    c["fail"][port] = 0
                    c["until"][port] = now + REMOTE_TTL
                else:
                    n = c["fail"][port] = c["fail"].get(port, 0) + 1
                    c["until"][port] = now + REMOTE_BACKOFF[min(n, len(REMOTE_BACKOFF)) - 1]
    return [rows[p] for _, p in state["cluster"]]


def task_rows(limit: int = 6) -> list[dict]:
    rows = []
    for p in glob.glob(os.path.join(TASKS, "*.json")):
        try:
            d = json.load(open(p))
        except Exception:                                      # noqa: BLE001
            continue
        rows.append({"attemptId": d.get("attemptId"), "ordinal": d.get("ordinal"),
                     "phase": d.get("phase"), "terminalReason": d.get("terminalReason"),
                     "namespace": d.get("outputNamespace"),
                     "runtimeGeneration": d.get("runtimeGeneration"),
                     "progress": d.get("lastProgressPercent"), "stage": d.get("lastProgressStage"),
                     "delivered": bool(d.get("deliveredAtMs")),
                     "deliveredAtMs": d.get("deliveredAtMs"),
                     "progressAtMs": d.get("lastProgressAtMs"),
                     "createdAtMs": d.get("createdAtMs"), "path": p,
                     # 同类 cohort：档位 / 能力 / Turbo 决定 ③ 段的正常时长，别的都不参与
                     "edition": (d.get("request") or {}).get("edition"),
                     "capability": (d.get("request") or {}).get("capability"),
                     "turbo": bool((d.get("request") or {}).get("turbo")),
                     "duration": (d.get("request") or {}).get("nodeSettings", {}).get("duration"),
                     "resolution": (d.get("request") or {}).get("nodeSettings", {}).get("resolution")})
    rows.sort(key=lambda r: r.get("createdAtMs") or 0, reverse=True)
    return rows[:limit]


def background_key() -> tuple[bool, str]:
    cfg = os.path.join(COMFY_CLI_HOME, "config.ini")
    if not os.path.isfile(cfg):
        return False, f"缺 {cfg}"
    txt = open(cfg).read()
    m = re.search(r"^\s*background\s*=\s*\(([^)]*)\)", txt, re.M)
    if not m:
        return False, "config.ini 里没有 background 键"
    parts = [x.strip() for x in m.group(1).split(",")]
    got = (parts[0], int(parts[1])) if len(parts) >= 2 else (None, None)
    return got == expected_background(), f"background = {got[0]}:{got[1]}"


def listening_pids(port: int) -> list[int]:
    if not shutil.which("lsof"):
        return []
    try:
        out = subprocess.run(["lsof", "-nP", f"-iTCP:{port}", "-sTCP:LISTEN", "-t"],
                             capture_output=True, text=True, timeout=10)
        return sorted({int(x) for x in out.stdout.split()})
    except Exception:                                          # noqa: BLE001
        return []


def pgrep(pattern: str) -> list[int]:
    try:
        out = subprocess.run(["pgrep", "-f", pattern], capture_output=True, text=True, timeout=10)
        return sorted({int(x) for x in out.stdout.split()})
    except Exception:                                          # noqa: BLE001
        return []


def running_tasks(rows: list[dict] | None = None) -> list[dict]:
    """未落终态的 attempt。写操作子命令的统一闸门：这里有东西就得停手。"""
    return [r for r in (rows if rows is not None else task_rows(400))
            if (r.get("phase") or "") not in TERMINAL]


def _baseline_version() -> str:
    """patch-baseline.json 记录的 known-good 客户端版本（vendor 基线对应的版本）。"""
    try:
        with open(os.path.join(ROOT, "patch", "patch-baseline.json"), encoding="utf-8") as fh:
            return str(json.load(fh).get("app_version", ""))
    except (OSError, ValueError):
        return ""


def _installed_app_version() -> str:
    try:
        with open("/Applications/LibTV.app/Contents/Info.plist", "rb") as fh:
            return str(plistlib.load(fh).get("CFBundleShortVersionString", ""))
    except (OSError, plistlib.InvalidFileException):
        return ""


def _vendor_baseline_row(v1: str | None, v2: str | None) -> dict:
    """vendor 基线 vs 更新通道：版本差只是信息，不是故障；漂移只认 verify_patch 锚点。"""
    name = "vendor 基线 vs 更新通道"
    if v1 and v2 and v1 != v2:
        # vendor 刻意钉住 known-good（1.1.23），不等于更新通道当前安装版（1.1.22）很正常。
        # 旧判据拿它比 /Applications 报 ERR，会把「vendor 领先」误判成「vendor 过期」，
        # 诱导把已验证基线覆盖成未验证版本。
        return {"name": name, "level": INFO,
                "detail": f"vendor …{v1[:8]}（{_baseline_version()}）≠ 已安装原版 …{v2[:8]}（{_installed_app_version()}）",
                "hint": "vendor 钉在已验证 known-good；只有锚点 DRIFT 才需刷新基线，别按版本差盲覆"}
    return {"name": name, "level": OK if v1 == v2 else WARN, "detail": (v1 or "")[:16], "hint": ""}


def doctor(force: bool = False, probe_timeout: float = 4.0) -> tuple[list[dict], dict]:
    checks: list[dict] = []

    def add(name: str, level: str, detail: str, hint: str = ""):
        checks.append({"name": name, "level": level, "detail": detail, "hint": hint})

    bs = bundles()
    active = active_bundle(bs)
    # 锚点判定按内容指纹缓存：没变就沿用上次结果，别在每个体检周期 spawn verify_patch
    checks.extend(anchor_checks(bs, force=force))

    if not bs:
        add("补丁副本", ERR, "/tmp 下没有 LibTV-*.app 副本", "python3 ctl.py build --deploy --seed")
    elif len(bs) > 1:
        add("补丁副本并存", WARN,
            "、".join(f"{os.path.basename(b['path'])}({'跑着' if b['pids'] else '闲置'}, asar …{(b['sha'] or '')[:8]})"
                      for b in bs),
            "只留一个：正在跑的那个之外，闲置副本可 rm -rf，否则下次启动可能用到旧补丁副本")
    if active:
        add("当前承载补丁的副本", OK, f"{active['path']}（pid {', '.join(map(str, active['pids'])) or '未跑'}）")
    live = [b for b in bs if b["pids"]]
    if len(live) > 1:
        add("同时运行的实例", WARN, "、".join(os.path.basename(b["path"]) for b in live) + " 都在跑",
            "它们共用同一个受管 local-h3（同一份任务台账），互相踩；只留一个窗口")

    a, b = sha(BUILD_ASAR), (active["sha"] if active else None)
    if a is None:
        add("补丁产物", ERR, f"缺 {BUILD_ASAR}", "跑 ./patch/build.sh")
    elif b is None:
        add("运行副本", ERR, "没有可用的 /tmp/LibTV-*.app", "python3 ctl.py build --deploy --seed（/tmp 里的副本会被清理）")
    elif a != b:
        add("产物 == 运行副本", WARN, f"sha 不同：build …{a[:8]} / 运行 …{b[:8]}",
            "python3 ctl.py build --deploy 覆盖（运行副本里可能有手工探针，会一并冲掉）")
    else:
        add("产物 == 运行副本", OK, a[:16])

    checks.append(_vendor_baseline_row(sha(VENDOR_ASAR), sha(VENDOR_ASAR2)))

    exe_missing = [b for b in bs if not os.path.isfile(os.path.join(b["path"], "Contents/MacOS/LibTV Desktop"))]
    if exe_missing:
        add("副本可执行", ERR, "、".join(os.path.basename(b["path"]) for b in exe_missing) + " 缺主程序二进制",
            "./patch/build.sh --seed-bundle 重建")

    alive = [p for p in LISTEN_PORTS if port_open(p)]
    if len(alive) == len(LISTEN_PORTS):
        add("通路 2 转发器", OK, f"127.0.0.1:{alive} 全部在听（models 族可用）")
    elif alive:
        add("通路 2 转发器", WARN, f"只有 {alive} 在听，缺 {sorted(set(LISTEN_PORTS) - set(alive))}",
            "先 python3 ctl.py down 再 python3 ctl.py up（半套监听会让 models 族随机失败）")
    else:
        add("通路 2 转发器", WARN, "8188/8189/8190 都没在听",
            "python3 ctl.py up（= proxy.py --multi，否则 comfy-cli 的 models 族全部失败）")

    # 常驻形态单独一格：服务没装 ≠ 通路 2 坏了（手工 ctl up 也在听），但重启后一定会坏
    _inst, svc_loaded, svc_note = service_state()
    add("通路 2 常驻服务", OK if svc_loaded else WARN, svc_note,
        "" if svc_loaded else "python3 ctl.py install-service（RunAtLoad + KeepAlive）；"
                              "只想本次会话用就 ctl up")
    if _inst:
        drift = service_drift()
        add("常驻 proxy 副本 == 工作区", WARN if drift else OK,
            "一致" if not drift else f"过期/缺失 {drift}（服务跑 {SERVICE_DIR}）",
            "python3 ctl.py install-service --force（重写副本并重新 bootstrap）" if drift else "")

    # Design 是独立第三条线：没装服务就一句都不说（别把 LibTV 体检变成三通路巡检），
    # 但装了就必须报漂移 —— launchd 只会闷头跑旧副本，没人会发现。
    dsvc = design_service_info()
    if dsvc["installed"]:
        add(f"Design {DESIGN_SERVICE_LABEL} 常驻", OK if dsvc["loaded"] else WARN, dsvc["note"],
            "" if dsvc["loaded"] else
            "python3 ctl.py design-install-service --force（重新 bootstrap）；"
            "只想本次会话用就 design-uninstall-service 后 design-up")
        stale = dsvc.get("runtime_stale") or []
        add("常驻 design 副本 == 工作区", WARN if (dsvc["drift"] or stale) else OK,
            f"跑 {dsvc['dir']}" + ("" if not dsvc["drift"] else f"；过期/缺失 {dsvc['drift']}")
            + (f"；{'; '.join(stale)}" if stale else ""),
            "python3 ctl.py design-install-service --force（重写副本并重新 bootstrap）" if dsvc["drift"]
            else (f"launchctl kickstart -k {service_domain()}/{DESIGN_SERVICE_LABEL}"
                  "（副本已新于进程，只差重载）" if stale else ""))

    # 客户端升级的第 365 天：安装态还钉在旧 bundle 上，但 18188 照样应答 ——
    # 不比对就会把「健康」读错，所以只要状态根有 current.json 就报这一行。
    if os.path.isfile(os.path.join(DESIGN_DATA_DIR, "backend", "current.json")):
        dst = design_bundle_state()
        bad = dst["drift"] or dst["bundle"] is None
        add("Design 安装态 == app bundle", WARN if bad else OK,
            dst["note"] or "/".join(dst["bundle"]) +
            ("（我方预置）" if dst["managedBy"] == design_proxy.MARKER else "（官方安装态）"),
            "" if not bad else
            ("确认 /Applications/MiniMax Design.app 的 hub/backend-bundle.json 还在、形状没改"
             if dst["bundle"] is None else
             "python3 ctl.py design-down --purge-state && python3 ctl.py design-up"
             "（会短暂停 18188），再 design-models status-all 看 pins 漂移"))

    # 双链路自动回退：三条线共用同一份偏好链路档案，resolve_cluster 按实例可达性选入口
    # sidecar 钉死会盖掉档案 —— 那等于「按了按钮只切了两条线」，必须 WARN 而不是沉默。
    prof = upstream_state()
    if os.path.isfile(shim.UPSTREAM_CONFIG):
        add("上游档案（内/外网）", WARN, f"{prof['label']}：{shim.UPSTREAM_CONFIG} 钉死了上游",
            "档案切不动通路 1；删掉那份 sidecar（只服务测试/手工钉死）再 python3 ctl.py upstream set …"
            "；自动链路回退也只在非钉死形态生效")
    else:
        pref = prof.get("preferred", prof["profile"])
        links = " / ".join(dict.fromkeys(f"{h}:{p}" for h, p in prof["cluster"]))
        add("上游链路（自动回退）", OK,
            f"同一批 3 个实例 · 偏好 {PROFILE_LABEL.get(pref, pref)}（{pref}）· 当前 {links}",
            "两条入口只需 reachability 自动选择，业务上不区分内外网；无需 VPN 或手切档案")

    ok, detail = background_key()
    exp = expected_background()
    add("comfy-cli background 键", OK if ok else ERR, detail,
        "" if ok else f"应为 background = ({exp[0]}, {exp[1]}, 1)"
                      "（指向当前可达实例；python3 ctl.py upstream sync-background 可只改这一项）")

    ups = remote_probe(timeout=probe_timeout, force=force)
    for u in ups:
        if u["up"]:
            free = min((g["vram_free_gb"] for g in u["gpus"]), default=0.0)
            tight = free < 10.0
            add(f"远端 {u['port']}", WARN if tight else OK,
                f"{u['version']} · {gpu_line(u)}",
                "显存吃紧：两条通路同时提交会互相排队（3 张 4090）" if tight else "")
        else:
            backoff = (f"（{int(u['cached_s'])}s 前的失败，{int(u['retry_in'])}s 后重试）"
                       if "cached_s" in u else "")
            add(f"远端 {u['port']}", ERR, f"{u['error']}{backoff}",
                "集群/端口不通；别用 launch_comfyui 去'修'")

    rows = task_rows(limit=200)
    running = running_tasks(rows)
    add("正在生成的任务", INFO if running else OK,
        f"{len(running)} 个 running / 共 {len(rows)} 个 attempt",
        "有 running 时不要 pkill shim，也不要 --deploy/重部署" if running else "")

    return checks, {"upstreams": ups, "recent": rows[:6], "rows": rows,
                    "running": running, "bundles": bs,
                    "profile": prof["profile"], "profile_label": prof["label"],
                    "profile_path": prof["path"]}


def status(ups: list | None = None, bs: list | None = None,
           attempts: list | None = None) -> dict:
    bs = bundles() if bs is None else bs              # 一屏里 doctor 已经发现过副本，别重复扫 + 重复 sha
    procs = {
        "LibTV(补丁副本)": pgrep(r"/private/tmp/LibTV-[^/]+\.app/Contents/MacOS/LibTV"),
        "shim(主程序子进程)": pgrep("python_embeded/python.exe"),
        "proxy.py": proxy_pids(),  # 仓库与受管服务副本；别匹配 design_proxy.py 或其他项目
    }
    ports = {p: listening_pids(p) for p in LISTEN_PORTS}
    rows = task_rows() if attempts is None else attempts
    jobs = []
    for p in sorted(glob.glob(os.path.join(COMFY_CLI_HOME, "jobs", "*.json")),
                    key=os.path.getmtime, reverse=True)[:4]:
        try:
            d = json.load(open(p))
        except Exception:                                      # noqa: BLE001
            continue
        jobs.append({"file": os.path.basename(p), "status": d.get("status"),
                     "host": d.get("host"), "port": d.get("port"),
                     "workflow": d.get("workflow"), "outputs": len(d.get("outputs") or [])})
    logs = {n: (os.path.getsize(f), int(os.path.getmtime(f)))
            for n, f in [(os.path.basename(f), f) for f in
                         glob.glob(os.path.join(LOGS, "*.log"))]
            if os.path.isfile(f)}
    if ups is None:            # 展示层会复用 doctor 已经抓过的那份，别为一屏打两次远端
        with ThreadPoolExecutor(max_workers=3) as ex:
            ups = list(ex.map(lambda hp: system_stats(*hp), upstream_cluster()))
    return {"procs": procs, "bundles": bs, "ports": ports, "attempts": rows,
            "comfy_jobs": jobs, "logs": logs, "upstreams": ups, "design": design_summary()}


def show_checks(checks: list[dict], extra: dict) -> int:
    mark = {OK: "✅", WARN: "⚠️", ERR: "❌", INFO: "ℹ️"}
    errors = 0
    for c in checks:
        errors += c["level"] == ERR
        print(f"{mark[c['level']]} {c['name']:38s} {c['detail']}")
        if c["hint"]:
            print(f"   ↳ {c['hint']}")
    print()
    if extra["running"]:
        print(f"⚠️ 有 {len(extra['running'])} 个任务在跑：此刻别重部署 shim / 别 pkill")
    else:
        print("无 running 任务，可以安全重部署。")
    print("（doctor 只读：不改文件、不重启进程、不碰远端）")
    return 1 if errors else 0


def show_status(s: dict) -> None:
    print("补丁副本（/tmp）")
    for b in s["bundles"]:
        print(f"  {os.path.basename(b['path']):16s} asar …{(b['sha'] or '')[:8]}"
              f"  {'跑着 pid ' + ' '.join(map(str, b['pids'])) if b['pids'] else '闲置'}"
              f"  {time.strftime('%m-%d %H:%M', time.localtime(b['mtime']))}")
    if len(s["bundles"]) > 1:
        print("  ⚠️ 并存多个副本：启动前确认用的是哪个")
    print("进程")
    for name, pids in s["procs"].items():
        print(f"  {name:22s} {' '.join(map(str, pids)) or '—'}")
    print("本机端口（8188/8189/8190 → comfy-cli 硬编码回落口）")
    print("  " + "  ".join(f"{p}:{','.join(map(str, v)) or '—'}" for p, v in s["ports"].items()))
    print(f"远端（档案 {upstream_state()['profile']}）")
    for u in s["upstreams"]:
        print(f"  {u['host']}:{u['port']:<5}" + (f" {u['version']} · {gpu_line(u)}" if u["up"] else f" DOWN {u['error']}"))
    print("最近 attempt（通路 1）")
    for r in s["attempts"]:
        print(f"  #{r.get('ordinal'):<3} {str(r.get('phase')):<12} {str(r.get('terminalReason')):<22}"
              f" gen={r.get('runtimeGeneration')} {r.get('progress')}% delivered={r.get('delivered')}")
    print("最近 comfy job（通路 2）")
    for j in s["comfy_jobs"]:
        print(f"  {j['status']:<10} {j['host']}:{j['port']} {os.path.basename(str(j['workflow']))} out={j['outputs']}")
    print("日志（按最近修改）")
    total = sum(v[0] for v in s["logs"].values())
    for n, (size, mt) in sorted(s["logs"].items(), key=lambda kv: kv[1][1], reverse=True)[:4]:
        print(f"  {n:<14} {size:>10,} B  {time.strftime('%m-%d %H:%M', time.localtime(mt))}")
    print(f"  共 {len(s['logs'])} 个，合计 {total:,} B")


LOGS = os.environ.get("H3_LOG_DIR") or os.path.join(APP_DIR, "logs")   # 与 shim/proxy 同一个开关，便于用 fixture 冒烟
# Design 客户端自己的 gateway 日志：编译发生在它连接 18188 之前，proxy 完全看不到。
# 测试设置 H3_LOG_DIR 时一并隔离，避免合成用例读到真实任务。
GATEWAY_LOGS = (os.path.join(LOGS, "gateway") if os.environ.get("H3_LOG_DIR")
                else os.path.expanduser("~/Library/Application Support/@hilo/desktop/logs/gateway"))
SRC_PATTERNS = {"shim": "h3-shim*.log", "proxy": "h3-proxy*.log", "main": "main*.log",
                "design": "design-proxy.jsonl", "gateway": "gateway-*.log"}
GATEWAY_DIAG_STAGES = {"provider.submit.begin", "comfy.compile.begin", "comfy.submit.begin",
                       "comfy.failed", "provider.submit.end", "provider.status"}
# 主进程日志 90% 是 product.business 网络噪声，白名单只留能定位问题的 scope/msg
MAIN_SCOPES = ("host.local-h3",)
MAIN_MSGS = ("h3-observation-failed", "h3-observation-abandoned",
             "h3-task-runtime-crashed", "runtime-start-timeout",
             "generation-failed", "runtime-crashed", "root claim", "reconcile",
             "h3-runtime-vram-headroom")
LVL_ORDER = {"debug": 0, "info": 1, "warn": 2, "error": 3}


def source_glob(name: str) -> str:
    # Design proxy 是独立产品线，事件流在 ~/.hub；gateway 又是客户端自己的日志目录。
    base = (design_proxy.DEFAULT_DATA_DIR if name == "design"
            else GATEWAY_LOGS if name == "gateway" else LOGS)
    return os.path.join(base, SRC_PATTERNS[name])


def sources(want: list[str]) -> dict[str, list[str]]:
    out = {}
    for w in want:
        out[w] = sorted(glob.glob(source_glob(w)), key=os.path.getmtime, reverse=True)
    return out


# 只读文件尾部：main*.log 单个 5 MB、共 47 MB，全量 parse 会让 tail 自己变成瓶颈。
# 但「读多少」跟「窗口里有几条新事件」完全脱钩：实测每 tick 读 14 个文件 / 33 MB / 27k 行，
# 30 min 窗口最后只剩几百条 —— 于是按文件记游标（inode + 已消费到的偏移），
# 只读上次没读过的字节、解析结果留在内存里，--since 只在缓存出的事件上现过滤（不进缓存，
# 否则换窗口会读到旧结果的空集）。判据：游标结果必须与冷读全量逐事件相等。
TAIL_MAX_BYTES = 3_000_000
TAIL_KEEP_S = 600.0
TAIL_MAX_FILES = 32
_TAIL_CACHE: dict = {}


def _gateway_line_event(d: dict) -> dict | None:
    """只保留生成诊断与最终 task failed；gateway 其余 HTTP/插件日志不进观察层缓存。"""
    msg = str(d.get("msg") or "")
    if msg.startswith("[generation-diagnostic] "):
        try:
            data = json.loads(msg.split("[generation-diagnostic] ", 1)[1])
        except ValueError:
            return None
        stage = str(data.get("stage") or "")
        if stage not in GATEWAY_DIAG_STAGES or not data.get("task_id"):
            return None
        lvl = ("error" if stage == "comfy.failed"
               or (stage == "provider.submit.end" and data.get("outcome") in ("rejected", "failed", "error"))
               or (stage == "provider.status" and data.get("outcome") == "failed")
               else "warn" if stage == "provider.status" and data.get("outcome") == "unknown"
               else "info")
        return {"ts": d.get("timestamp"), "src": "gateway", "msg": f"gateway.{stage}",
                "lvl": lvl, "data": data}
    m = re.match(r"^\[task\] failed id=(\S+) code=(\S+) retries=(\d+):\s*(.*)$", msg)
    if not m:
        return None
    data = {"task_id": m.group(1), "code": m.group(2), "retries": int(m.group(3)),
            "message": m.group(4)}
    return {"ts": d.get("timestamp"), "src": "gateway", "msg": "gateway.task.failed",
            "lvl": "error", "data": data}


def _line_event(chunk: bytes, name: str) -> dict | None:
    """一行 → 事件 dict（带 _t/_file），或 None（非 JSON、半行、主进程白名单外）。"""
    text = chunk.decode("utf-8", "replace").strip()
    if not text.startswith("{"):
        return None                                    # stderr 兜底行 / 半行
    try:
        d = json.loads(text)
    except ValueError:
        return None
    if name.startswith("gateway-"):
        d = _gateway_line_event(d)
        if d is None:
            return None
    elif d.get("src") == "main":
        s, m = str(d.get("scope", "")), str(d.get("msg", ""))
        if not any(s.startswith(p) for p in MAIN_SCOPES) and not any(k in m for k in MAIN_MSGS):
            return None
    d["_t"] = _epoch(d.get("ts") or d.get("timestamp"))
    d["_file"] = name
    return d


def _scan_tail(path: str, size: int, max_bytes: int, from_off: int | None) -> tuple[list, int]:
    """[起点, size) 的字节 → [(行起始偏移, 事件)]，加上「已完整消费到的偏移」。

    from_off=None 是冷读：只取尾部 max_bytes 窗口，窗口开头那半行照旧丢掉。
    没换行结尾的最后一行不解析（下次 append 再读），免得把半行当成一行。
    """
    pos = max(0, size - max_bytes) if from_off is None else from_off
    drop_first = from_off is None and pos > 0
    try:
        with open(path, "rb") as fh:
            fh.seek(pos)
            data = fh.read(size - pos)
    except OSError:
        return [], pos
    end = pos + len(data)
    consumed = end
    if data and not data.endswith(b"\n"):
        nl = data.rfind(b"\n")
        consumed = pos + nl + 1 if nl >= 0 else pos
    rows: list = []
    off = pos
    for i, chunk in enumerate(data.split(b"\n")):
        line_end = off + len(chunk)
        if not (i == 0 and drop_first) and line_end < consumed:
            ev = _line_event(chunk, os.path.basename(path))
            if ev is not None:
                rows.append((off, ev))
        off = line_end + 1
    return rows, consumed


def tail_events(path: str, max_bytes: int = TAIL_MAX_BYTES) -> list[dict]:
    """一个日志文件尾部窗口里的全部事件（未过 --since）；同一份内容第二次调用不再读盘。"""
    try:
        st = os.stat(path)
    except OSError:
        _TAIL_CACHE.pop(path, None)
        return []
    ent = None if no_cache() else _TAIL_CACHE.get(path)
    if ent is not None and (ent["ino"] != st.st_ino or ent["consumed"] > st.st_size
                            or max_bytes > ent["cap"]):
        ent = None                       # 换 inode / 被截断 / 要更宽的窗口 → 退回冷读
    if ent is None:
        new, consumed = _scan_tail(path, st.st_size, max_bytes, None)
        if no_cache():
            return [e for _, e in new]
        ent = {"ino": st.st_ino, "consumed": consumed, "rows": [], "cap": max_bytes, "used": 0.0}
        _TAIL_CACHE[path] = ent
    elif st.st_size > ent["consumed"]:
        new, consumed = _scan_tail(path, st.st_size, max_bytes, ent["consumed"])
        ent["consumed"] = consumed
    else:
        new = []
    # 窗口边界用「行起始偏移」判，跟冷读 seek 到 size-max_bytes 同一条线：
    # seek 点 > 0 时那半行一定被丢（起始偏移 <= seek 点），seek 点 == 0 时整行都留。
    floor = st.st_size - max_bytes
    ent["rows"] = [(o, e) for o, e in ent["rows"] if floor <= 0 or o > floor]
    ent["rows"].extend(new)
    now = time.monotonic()
    ent["used"] = now
    if len(_TAIL_CACHE) > TAIL_MAX_FILES:              # 轮转掉的旧日志别再占着内存
        for p in [p for p, e in _TAIL_CACHE.items()
                  if now - e["used"] > TAIL_KEEP_S or not os.path.exists(p)]:
            _TAIL_CACHE.pop(p, None)
    return [e for _, e in ent["rows"]]


def clear_caches() -> None:
    """作废全部模块级缓存（--no-cache / H3_CTL_NO_CACHE=1，或改了日志目录后自测）。"""
    _ANCHOR_CACHE.update(key=None, ts=0.0, rows=[])
    _REMOTE_CACHE.update(rows={}, fail={}, until={}, last={}, profile="")
    _HEALTH_CACHE.update(ts=0.0, checks=[], extra={})
    _COLD_STATUS.update(ts=0.0, st=None)
    _TAIL_CACHE.clear()
    shim._LINK_CACHE.update(key=None, ts=0.0, cluster=[], chosen={})


def _epoch(ts) -> float:
    """两套日志的 ts 实测都是 UTC 带 `Z`（`main*.log` 里 `+08:00` 出现 0 次），但本工具显示本地钟；
    字符串比较会差 8 小时，必须先归一到 epoch（偏移写法也兼容，防上游改格式）。"""
    m = re.fullmatch(r"(\d{4}-\d{2}-\d{2})T(\d{2}):(\d{2}):(\d{2})(?:\.(\d+))?(Z|[+-]\d{2}:?\d{2})?",
                     str(ts or "").strip())
    if not m:
        return 0.0
    e = float(calendar.timegm(time.strptime(f"{m.group(1)} {m.group(2)}:{m.group(3)}:{m.group(4)}",
                                            "%Y-%m-%d %H:%M:%S")))
    if m.group(5):
        e += float("0." + m.group(5))
    tz = m.group(6)
    if tz and tz != "Z":
        digits = tz[1:].replace(":", "")
        e -= (1 if tz[0] == "+" else -1) * (int(digits[:2]) * 3600 + int(digits[2:]) * 60)
    return e


def parse_events(files: list[str], cutoff: str = "") -> list[dict]:
    """按 source→files 的顺序合流再排序；返回的是缓存里那批 dict，调用方别就地改。"""
    evs = []
    cut = _epoch(cutoff) if cutoff else 0.0
    for f in files:
        for e in tail_events(f):
            if cut and e["_t"] < cut:
                continue
            evs.append(e)
    evs.sort(key=lambda d: (d["_t"], d.get("seq", 0)))
    return evs


def since_iso(spec: str) -> str:
    if not spec:
        return ""
    m = re.fullmatch(r"(\d+)([smhd])", spec)
    if not m:
        raise SystemExit(f"--since 要形如 90s / 15m / 2h / 3d，不是 {spec!r}")
    secs = int(m.group(1)) * {"s": 1, "m": 60, "h": 3600, "d": 86400}[m.group(2)]
    return time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(time.time() - secs))


def cells(text: str) -> int:
    """终端列宽：中日韩/全角算 2 列 —— str.ljust 按字符补会把中文行整行错开。"""
    return sum(2 if unicodedata.east_asian_width(ch) in "WF" else 1 for ch in text)


def pad(text: str, width: int) -> str:
    return text + " " * max(0, width - cells(text))


def cut(text: str, width: int, ellipsis: bool = True) -> str:
    """按显示列截断（不会切半个宽字符）；只有真截了才补省略号。"""
    if width <= 0:
        return ""
    if cells(text) <= width:
        return text
    budget = width - (1 if ellipsis else 0)
    out, used = [], 0
    for ch in text:
        step = 2 if unicodedata.east_asian_width(ch) in "WF" else 1
        if used + step > budget:
            break
        out.append(ch)
        used += step
    return "".join(out) + ("…" if ellipsis else "")


def wrap(text: str, width: int) -> list[str]:
    """按显示列折行（钻取的整段 JSON 用它，curses 里才不会溢出屏幕）。"""
    if width <= 0:
        return [text]
    out, cur = [], ""
    for ch in text:
        step = 2 if unicodedata.east_asian_width(ch) in "WF" else 1
        if cells(cur) + step > width:
            out.append(cur)
            cur = ""
        cur += ch
    if cur:
        out.append(cur)
    return out or [""]


def fmt_event(e: dict, width: int = 150) -> str:
    data = json.dumps(e.get("data") or {}, ensure_ascii=False)
    t = e.get("_t") or 0.0
    # 显示本地时间：主进程 ts 带 +08:00、我方带 Z，直接切片会把两套时钟混着排
    clock = f"{time.strftime('%H:%M:%S', time.localtime(t))}.{int((t % 1) * 1000):03d}" if t else str(e.get("ts", ""))[11:23]
    head = (f"{clock} {str(e.get('lvl', 'info')):<5} "
            f"{str(e.get('src', '?')):<5} {pad(str(e.get('msg', '')), 24)} ")
    return head + cut(data, max(0, width - cells(head)))


def _tail_match(e: dict, args) -> bool:
    """初始批次与 --follow 共用同一套过滤，别让后续行绕过 --scope/--grep/--attempt。"""
    if args.scope and args.scope not in f"{e.get('scope','')} {e.get('msg','')}":
        return False
    if args.level and LVL_ORDER.get(str(e.get("lvl")), 1) < LVL_ORDER[args.level]:
        return False
    for needle in (args.grep, args.attempt):
        if needle and needle.lower() not in json.dumps(e, ensure_ascii=False).lower():
            return False
    return True


def do_tail(args) -> int:
    srcs = sources([w for w in re.split(r"[,\s]+", args.src) if w])
    for name, files in srcs.items():
        if not files:
            print(f"ℹ️  没有 {name} 事件流（{source_glob(name)}），它可能从没起过",
                  file=sys.stderr)
    evs = parse_events([f for fs in srcs.values() for f in fs], since_iso(args.since))
    evs = [e for e in evs if _tail_match(e, args)]
    if args.max:
        evs = evs[-args.max:]
    if args.json:
        print(json.dumps(evs, ensure_ascii=False, indent=2))
    else:
        for e in evs:
            print(fmt_event(e))
        print(f"—— {len(evs)} 条（src={args.src} since={args.since or '全部'}）", file=sys.stderr)

    if not args.follow:
        return 0
    offs = {f: os.path.getsize(f) for fs in srcs.values() for f in fs}
    print("── follow（Ctrl-C 退出）", file=sys.stderr)
    try:
        while True:
            time.sleep(1)
            for fs in srcs.values():
                for f in fs:
                    try:
                        size = os.path.getsize(f)
                    except OSError:
                        continue
                    if size < offs.get(f, 0):            # 轮转：文件被换小
                        offs[f] = 0
                    if size == offs.get(f, 0):
                        continue
                    with open(f, "rb") as fh:
                        fh.seek(offs[f])
                        chunk = fh.read()
                    offs[f] = size
                    for line in chunk.decode("utf-8", "replace").splitlines():
                        line = line.strip()
                        if not line.startswith("{"):
                            continue
                        try:
                            e = json.loads(line)
                        except ValueError:
                            continue
                        if not _tail_match(e, args):
                            continue
                        print(fmt_event(e))
    except KeyboardInterrupt:
        return 0


def do_explain(args) -> int:
    """事件流 × 任务台账 × §7 失效表 → 根因候选。给 AI 的是结论+证据，不是 47 MB 原文。"""
    srcs = sources(["shim", "proxy", "main"])
    evs = parse_events([f for fs in srcs.values() for f in fs], since_iso(args.since))
    by: dict[str, list] = {}
    for e in evs:
        by.setdefault(str(e.get("msg")), []).append(e)
    rows = task_rows(40)
    out = []

    def f(level: str, claim: str, evidence: str, next_step: str = "") -> None:
        out.append({"level": level, "claim": claim, "evidence": evidence, "next": next_step})

    # 事件归属：主进程 spawn 的 shim 一定拿到 --output-directory（事件里叫 host_spawned）。
    # start 可能落在 --since 之外（shim 会跑很久），所以归属用全量 start 判，证据仍按窗口取。
    all_starts = [e for e in parse_events(srcs.get("shim", []), "") if e.get("msg") == "start"]

    def host_sp(st: dict) -> bool:
        if "host_spawned" in st:
            return bool(st["host_spawned"])
        return bool(st.get("outputs"))        # 旧事件没有显式标记，退回同一判据

    real_sids = {s.get("sid") for s in all_starts if host_sp(s.get("data") or {})}
    noise_sids = {s.get("sid") for s in all_starts if not host_sp(s.get("data") or {})}
    if noise_sids:
        bad = [s for s in all_starts if s.get("sid") in noise_sids]
        f(WARN, f"{len(bad)} 次 shim start 不带 outputs —— 不是主进程 spawn 的（手工或测试）",
          fmt_event(bad[-1]), "手工起 shim 会和受管实例抢同一个 local-h3 目录；只在 tests/ 里这么干")

    # 只信两类：主进程 spawn 的 shim 的事件、以及非 shim 源。单测在进程内直接调 shim 函数
    # 留下的事件（有事件、没 start）一律剔除，否则 explain 会把回归测试当生产证据
    def trusted(e: dict) -> bool:
        if e.get("src") == "shim":
            return e.get("sid") in real_sids
        return e.get("sid") not in noise_sids

    dropped = [e for e in evs if not trusted(e)]
    evs = [e for e in evs if trusted(e)]
    by = {}
    for e in evs:
        by.setdefault(str(e.get("msg")), []).append(e)

    if real_sids:
        ref = [s for s in all_starts if s.get("sid") in real_sids]
        f(OK, f"主进程 spawn 的 shim 起过 {len(ref)} 次，最近 pid={ref[-1].get('pid')}",
          fmt_event(ref[-1]), "多次 start = 每次 pkill/更新都会 generation++（这是唯一重载开关）")
        orphan = [e for e in dropped if e.get("src") == "shim"]
        if orphan:
            f(INFO, f"{len(orphan)} 条 shim 事件被剔除（没有对应 start，或来自手工/测试 spawn）",
              fmt_event(orphan[-1]), "tests/ 已用 H3_LOG_DIR 隔离；还看到就说明有脚本没设")
    else:
        stray = [e for e in dropped if e.get("src") == "shim"]
        if srcs.get("shim"):
            f(WARN, "事件流里没有任何 host spawn 的 shim start —— 生产 shim 没在跑（刚部署完要等一次真生成）",
              fmt_event(stray[-1]) if stray else f"查 {srcs['shim']}",
              "python3 ctl.py doctor；确认 app 是从补丁副本启动的")
        else:
            f(ERR, f"{args.since} 内连 shim 事件流文件都没有 —— 补丁没生效，或 app 不是从补丁副本起的",
              "（无 h3-shim.log）", "python3 ctl.py doctor")
    if by.get("attestation.fd3_failed"):
        f(WARN, "fd3 报告通道失败，走了 stdout 兜底", fmt_event(by["attestation.fd3_failed"][-1]))
    if by.get("prompt.rejected"):
        e = by["prompt.rejected"][-1]
        f(ERR, "提交即失败（/prompt 非 200）", fmt_event(e),
          "对照 /tmp/h3_probe/prompt.json 与 tests/test_history_contract.py")
    if by.get("upstream.error"):
        e = by["upstream.error"][-1]
        f(ERR, "shim → 远端不通", fmt_event(e), "先看远端实例是否还活着（别用 launch_comfyui 修）")
    if by.get("history.normalized"):
        e = by["history.normalized"][-1]
        f(OK, f"契约归一化在起作用：history 被改写 {len(by['history.normalized'])} 次", fmt_event(e))
    for e in by.get("upload.normalized", [])[-1:]:
        d = e.get("data") or {}
        if d.get("asset_dropped"):
            f(WARN, "上传素材被丢弃（asset 不完整）", fmt_event(e), "H3 会缺参考，先确认上游给的键集")
    bf = by.get("output.backfilled", [])
    if bf:
        f(OK, f"产物回写本地 {len(bf)} 次", fmt_event(bf[-1]))
    for msg, level, claim, nxt in [
        ("h3-observation-failed", ERR, "主进程产物观测失败（§3.6 产物项键集）",
         "跑 python3 tests/test_history_contract.py"),
        ("runtime-start-timeout", ERR, "补丁失效：主进程等不到 runtime", "python3 ctl.py doctor && python3 ctl.py build --deploy"),
        ("h3-task-runtime-crashed", ERR, "主进程观察到 runtime 崩溃（最常见原因是 running 时 shim 被 pkill 或重部署）",
         "有 running 任务时绝不 pkill / 不重部署（LibTV-DESIGN §7）"),
        ("generation-failed", WARN, "远端缺权重或缺节点", "对照 /tmp/h3_probe/prompt.json 与远端模型池"),
        ("h3-runtime-vram-headroom-skipped", WARN, "主进程因远端显存余量不足跳过 runtime（任务压根没起）",
         "ctl doctor 看各端口 free；两条通路同时提交会互相抢卡"),
    ]:
        for k in list(by):
            if msg in k and by[k]:
                f(level, claim, fmt_event(by[k][-1]), nxt)
                break
    for e in (by.get("root claim") or [])[-1:]:
        f(INFO, "主进程 root claim 走了回退链（§2.2）", fmt_event(e))

    def attempts(needle: str) -> set:
        return {str((e.get("data") or {}).get("attemptId")) for e in evs
                if needle in str(e.get("msg")) and (e.get("data") or {}).get("attemptId")}

    shared = attempts("observation-failed") & attempts("runtime-crashed")
    if shared:
        f(INFO, "同一 attemptId 上既有「产物观测失败」又有「runtime 崩溃」→ 两个信号同源，别当两个故障查",
          f"attemptId={', '.join(sorted(shared))}")

    px = by.get("listen", [])
    conns = by.get("connection.closed", [])
    # listen 只在 proxy 启动时发一次，超出 --since 窗口就没了；按端口现判活跃，
    # 否则常驻几小时的 proxy 会被误报「通路 2 转发器没起」。
    live = [p for p in LISTEN_PORTS if port_open(p)]
    if len(live) == len(LISTEN_PORTS):
        f(OK, f"proxy 监听 {len(live)} 个端口（现判），窗口内转发 {len(conns)} 条连接",
          fmt_event(conns[-1]) if conns else fmt_event(px[-1]) if px else
          "127.0.0.1:" + ",".join(map(str, live)))
    else:
        f(WARN, f"proxy 只监听 {live}（缺 {sorted(set(LISTEN_PORTS) - set(live))}）",
          fmt_event(px[-1]) if px else f"查 {srcs['proxy'] or '（无 h3-proxy.log）'}",
          "python3 ctl.py up（proxy.py --multi）")
    bad = by.get("upstream.unreachable") or []
    if bad:
        # 单次历史超时不等于现在还断：按当前三口可达性分级，别把旧Err当现场故障
        with ThreadPoolExecutor(max_workers=3) as ex:
            ups = list(ex.map(lambda hp: system_stats(hp[0], hp[1], timeout=4.0), upstream_cluster()))
        dead = [f"{u['host']}:{u['port']}" for u in ups if not u["up"]]
        last = bad[-1]
        if dead:
            f(ERR, "proxy → 远端不通", fmt_event(last),
              f"当前不可达：{', '.join(dead)}")
        else:
            f(WARN, f"窗口内 {len(bad)} 次 proxy → 远端超时，当前三口均可达（历史瞬时抖动）",
              fmt_event(last))

    for name in ("shim", "proxy"):
        hb = [e for e in by.get("heartbeat", []) if e.get("src") == name]
        if hb:
            age = time.time() - (hb[-1].get("_t") or 0.0)
            if age > 180:
                f(WARN, f"{name} 已 {int(age)}s 没发心跳（进程活着但不说话）", fmt_event(hb[-1]))

    now_ms = int(time.time() * 1000)
    for r in rows:
        if r["phase"] == "running" and r.get("progressAtMs"):
            idle = (now_ms - r["progressAtMs"]) / 1000
            if idle > 300:
                f(WARN, f"attempt {str(r['attemptId'])[:8]} 已 {int(idle)}s 无进度"
                        f"（phase=running, {r.get('stage')} {r.get('progress')}%）",
                  r["path"], "看 shim 的 history 轮询事件是否推进；远端显存见 ctl doctor")

    # 结论严重度排序（不能复用 LVL_ORDER：那是日志级别，OK/ERR 不在里面，会把 ERR 排到最后）
    sev = {ERR: 3, WARN: 2, INFO: 1, OK: 0}
    out.sort(key=lambda d: -sev.get(d["level"], 0))
    if args.json:
        print(json.dumps(out, ensure_ascii=False, indent=2))
    else:
        icon = {OK: "✅", WARN: "⚠️ ", ERR: "❌", INFO: "ℹ️ "}
        for d in out:
            print(f"{icon[d['level']]} {d['claim']}")
            print(f"     证据 {d['evidence']}")
            if d["next"]:
                print(f"     下一步 {d['next']}")
        if not out:
            print(f"{args.since} 窗口内没有可判定的事件")
    return 1 if any(d["level"] == ERR for d in out) else 0


# ────────────────────────────────────────────────── 冒烟判定（LibTV-DESIGN §9「真 app 冒烟脚本」）
# 把「真跑一次之后该看到什么」写成断言：事件链齐全 + 失败码缺席 + 台账终态 + 产物不变量 + 成片回流。
# 它不生成任务（生成仍靠人/agent 点 GUI），点完用这条命令判定，而不是靠回忆 —— 只读。
SMOKE_CHAIN = ("start", "bootstrap", "nodes.fetched", "attestation.built",
               "attestation.sent", "prompt.submitted", "history.normalized", "output.backfilled")
SMOKE_SHIM_BAD = ("prompt.rejected", "attestation.fd3_failed", "output.backfill_error",
                  "output.fetch_failed", "object_info.failed", "upstream.error",
                  "upstream_config.error")
SMOKE_MAIN_BAD = ("h3-observation-failed", "h3-observation-abandoned",
                  "h3-task-runtime-crashed", "runtime-start-timeout",
                  "generation-failed", "runtime-crashed")
# 交付副本：LibTV 把产物搬进项目 resources 并改名（video_00001_.mp4 → 视频_7.mp4），我方不控制新名
PROJECT_RES = os.path.expanduser(
    "~/Library/Application Support/LibTV Data/cache/LibTVCache/accounts/*/projects/*/resources")


def classify_main_failures(events: list[dict], attempt_id: str | None,
                           terminal_delivered: bool) -> tuple[dict[str, int], int]:
    """统计主进程失败码；只把已成功交付 attempt 的单次收尾观测超时降为 WARN。

    豁免必须同时满足：唯一一条 observation-failed、failures=1、attemptId 精确匹配、
    窗口内没有 observation-abandoned，且台账已 succeeded/delivered。其余失败码不参与豁免。
    """
    bad: dict[str, int] = {}
    observations = []
    for e in events:
        m = str(e.get("msg", ""))
        for k in SMOKE_MAIN_BAD:
            if k not in m:
                continue
            if k == "h3-observation-failed":
                observations.append(e)
            else:
                bad[k] = bad.get(k, 0) + 1

    own = [e for e in observations
           if str((e.get("data") or {}).get("attemptId") or "") == str(attempt_id or "")]
    only_timeout = (
        bool(attempt_id)
        and terminal_delivered
        and not bad.get("h3-observation-abandoned")
        and len(observations) == 1
        and len(own) == 1
        and (own[0].get("data") or {}).get("failures") == 1
    )
    waived = 0
    if observations:
        if only_timeout:
            waived = 1
        else:
            bad["h3-observation-failed"] = len(observations)
    return bad, waived


def sha256_file(path: str) -> str | None:
    h = hashlib.sha256()
    try:
        with open(path, "rb") as fh:
            for blk in iter(lambda: fh.read(1 << 20), b""):
                h.update(blk)
    except OSError:
        return None
    return h.hexdigest()


def do_smoke(args) -> int:
    cut = since_iso(args.since)
    cut_s = _epoch(cut)
    main_evs = parse_events(sources(["main"]).get("main", []), cut)
    rows = [r for r in task_rows(limit=args.limit) if (r.get("createdAtMs") or 0) / 1000 >= cut_s]
    res: list[dict] = []

    def chk(level: str, name: str, detail: str, hint: str = "") -> None:
        res.append({"level": level, "check": name, "detail": detail, "hint": hint})

    subj = None
    if args.attempt:
        subj = next((r for r in rows if str(r.get("ordinal")) == str(args.attempt)), None)
        if not subj:
            chk(ERR, "指定 attempt 在窗口内", f"--attempt {args.attempt} 不在 {args.since} 的台账里",
                "放宽 --since，或 `ctl status` 看 ordinal 分布")
    elif rows:
        subj = rows[0]
    else:
        chk(ERR, "有可判定的 attempt", f"{args.since} 窗口内台账为空",
            "先跑一次生成（补丁副本 + 托管环境在跑），或放宽 --since")

    if subj:
        try:
            led = json.load(open(subj["path"]))
        except Exception:                                      # noqa: BLE001
            led = {}
        ns = led.get("outputNamespace")
        gen = subj.get("runtimeGeneration")
        t0 = (subj.get("createdAtMs") or 0) / 1000
        t1 = (led.get("deliveredAtMs") or subj.get("progressAtMs") or time.time() * 1000) / 1000
        span = (t0 - 10, t1 + 120)

        # shim 进程往往先于 attempt 存在（托管环境开关一开就 spawn，之后多次提交复用同一个 pid），
        # 所以「进程身份 + 契约链」按 attempt 起点往前回看 6 h；--since 只框台账，不框事件流。
        look = min(_epoch(cut), t0 - 6 * 3600)
        iso_look = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(look))
        shim_all = parse_events(sources(["shim"]).get("shim", []), iso_look)
        by_pid: dict[int, list[dict]] = {}
        for e in shim_all:
            by_pid.setdefault(e.get("pid"), []).append(e)
        orphans = sorted({(e["pid"], e["_t"]) for evs in by_pid.values() for e in evs
                          if e["msg"] == "start" and not (e.get("data") or {}).get("host_spawned")})
        hot = [p for p, t in orphans if span[0] - 3600 <= t <= span[1] + 3600]
        # 只认「主进程 spawn 的那次 start」所属 pid；同一 generation 被重启过就取 attempt 之前最后一次
        cand = []
        for p, evs in by_pid.items():
            starts = [e for e in evs if e["msg"] == "start"
                      and (e.get("data") or {}).get("host_spawned")]
            boots = [e for e in evs if e["msg"] == "bootstrap"
                     and (e.get("data") or {}).get("generation") == gen]
            if starts and boots and starts[0]["_t"] <= t1 + 1:
                cand.append((starts[0]["_t"], p))
        pid = max(cand)[1] if cand else None
        chk(INFO if not orphans else (WARN if hot else INFO), "事件归属",
            f"回看到 {iso_look[:16]}：shim pid={sorted(k for k in by_pid if k)}，"
            f"受管 spawn（generation={gen}）={sorted(p for _, p in cand)}"
            + (f"；孤儿 start（非主进程 spawn）"
               f"{[(p, time.strftime('%m-%d %H:%M', time.localtime(t))) for p, t in orphans]}"
               if orphans else ""),
            (f"孤儿事件与本次 attempt 相隔不到 1 h（pid {hot}）—— 手工起的 shim 会与受管实例"
             "抢同一个 local-h3，已从判定剔除" if hot else
             "回看窗里有早于本次 attempt 的孤儿 start（测试/手工起的 shim），已剔除"))
        if not cand:
            chk(ERR, "受管 shim 的受控事件", f"找不到 generation={gen} 且 host_spawned 的 start+bootstrap",
                "托管环境可能没起（`runtime-start-timeout`），或 shim 事件被 H3_LOG_DIR 分到了别处")
        pev = sorted(by_pid.get(pid, []), key=lambda e: e["_t"]) if pid else []

        hit = {m: [e for e in pev if e["msg"] == m] for m in SMOKE_CHAIN}
        # 必须落在本次 attempt 跨度里的只有「这次生成」的三环；start/bootstrap/attestation 属进程生命周期，
        # 同一个 pid 可能已服务过更早的 attempt，所以那五环取「提交之前最近的一次」
        GEN_MSGS = ("prompt.submitted", "history.normalized", "output.backfilled")
        LIFECYCLE_MSGS = tuple(m for m in SMOKE_CHAIN if m not in GEN_MSGS)
        in_span = {m: [e for e in hit[m] if span[0] <= e["_t"] <= span[1]] for m in GEN_MSGS}
        ps_first = min((e["_t"] for e in in_span["prompt.submitted"]), default=t1)
        chain = {}
        for m in LIFECYCLE_MSGS:
            before = [e for e in hit[m] if e["_t"] <= ps_first + 1]
            if before:
                chain[m] = max(before, key=lambda e: e["_t"])
        for m in GEN_MSGS:
            if in_span[m]:
                pick = max if m == "output.backfilled" else min
                chain[m] = pick(in_span[m], key=lambda e: e["_t"])
        miss = [m for m in SMOKE_CHAIN if m not in chain]
        chk(ERR if miss else OK, "契约事件链齐全（§3/§4）",
            " → ".join(f"{m} {time.strftime('%H:%M:%S', time.localtime(chain[m]['_t']))}"
                       for m in SMOKE_CHAIN if m in chain) or "无")
        if miss:
            chk(ERR, "缺的环节", "缺 " + ", ".join(miss),
                "§7 失效表：卡在 spawned → attestation；缺 prompt.submitted → 提交/门禁")
        seq = [(m, chain[m]["_t"]) for m in SMOKE_CHAIN if m in chain]
        bad_order = [f"{a}({seq[i][1]:.0f}) > {b}({seq[i + 1][1]:.0f})"
                     for i, (a, ta) in enumerate(seq[:-1]) if ta > seq[i + 1][1]]
        chk(ERR if bad_order else OK, "链的顺序",
            f"{len(seq)} 环时间不降（本 pid 共 {len(hit['prompt.submitted'])} 次生成，只判本次）"
            if not bad_order else f"乱序：{bad_order}")
        out_of_span = [m for m in GEN_MSGS if not in_span[m]]
        chk(ERR if out_of_span else OK, "生成环节与 attempt 同窗",
            f"attempt 跨度 {time.strftime('%H:%M:%S', time.localtime(t0))}–"
            f"{time.strftime('%H:%M:%S', time.localtime(t1))}；"
            + " ".join(f"{m}×{len(in_span[m])}" for m in GEN_MSGS)
            + (f"；缺失/窗外：{out_of_span}" if out_of_span else ""))
        psub = in_span["prompt.submitted"]
        pids_seen = sorted({str((e.get("data") or {}).get("prompt_id")) for e in psub
                            if (e.get("data") or {}).get("prompt_id")})
        chk(OK if pids_seen else ERR, "prompt_id 存在",
            f"本次 attempt 的 prompt_id={pids_seen}" if pids_seen
            else f"跨度内 {len(psub)} 条 prompt.submitted，但没有一个带 prompt_id")

        bad = [m for m in SMOKE_SHIM_BAD if any(e["msg"] == m for e in pev)]
        lvl_err = [e for e in pev if str(e.get("lvl")) == "error"]
        chk(ERR if bad or lvl_err else OK, "shim 侧失败码缺席",
            ((f"命中 {bad}" if bad else "") + (f" lvl=error×{len(lvl_err)}" if lvl_err else ""))
            or f"pid {pid} 的 {len(pev)} 条事件无失败码")
        win_main = [e for e in main_evs if span[0] <= e["_t"] <= span[1]]
        terminal_delivered = subj["phase"] == "succeeded" and subj["delivered"]
        mbad, waived = classify_main_failures(win_main, subj.get("attemptId"), terminal_delivered)
        if waived:
            detail = ("h3-observation-failed×1 降为 WARN：failures=1、attemptId 匹配、"
                      "无 abandoned，且最终 succeeded/delivered（收尾观测超时）")
            if mbad:
                detail += f"；其余失败码 {mbad}"
        elif mbad:
            detail = str(mbad)
        else:
            detail = f"{len(win_main)} 条主进程白名单事件无失败码"
        chk(ERR if mbad else WARN if waived else OK, "主进程侧失败码缺席", detail,
            "逐条看 `ctl tail --src main --since …`，根因见 §7" if mbad else "")

        chk(OK if subj["phase"] == "succeeded" and subj["delivered"] else ERR,
            "台账终态",
            f"attempt #{subj.get('ordinal')} phase={subj['phase']} "
            f"reason={subj.get('terminalReason')} delivered={subj['delivered']} "
            f"generation={gen} namespace={str(ns)[:8]}")
        if subj["phase"] != "succeeded":
            chk(ERR, "本次冒烟不通过的原因", f"phase={subj['phase']}（非 succeeded）",
                "§7：interrupted 多半是任务 running 时动了运行体；failed 看 generation-failed")

        bf = in_span["output.backfilled"] or hit["output.backfilled"]
        tgt = (bf[-1].get("data") or {}).get("target") if bf else None
        if not tgt:
            chk(ERR, "产物落盘", "没有 output.backfilled 事件",
                "§3.7/§3.9：先落盘再返回 /history；模型名不对会导致远端产物坐标取不到")
        else:
            st = os.stat(tgt) if os.path.isfile(tgt) else None
            d = bf[-1]["data"]
            kin = os.listdir(os.path.dirname(tgt)) if st else []
            got = sha256_file(tgt) if st else None
            ok_mode = st is not None and (st.st_mode & 0o777) == 0o600
            ok_link = st is not None and st.st_nlink == 1
            ok_only = st is not None and len(kin) == 1
            ok_sha = st is not None and got is not None and got.startswith(str(d.get("sha8")))
            ok_size = st is not None and st.st_size == d.get("bytes")
            ok_ns = bool(ns) and os.path.basename(os.path.dirname(tgt)) == ns
            chk(ERR if not (st and all([ok_mode, ok_link, ok_only, ok_sha, ok_size, ok_ns])) else OK,
                "产物不变量（§3.7）",
                f"{os.path.relpath(tgt, MANAGED)} {st.st_size if st else '缺'} B "
                f"mode={'0600' if ok_mode else oct(st.st_mode & 0o777) if st else '—'} "
                f"nlink={st.st_nlink if st else '—'} 同目录文件={len(kin)} "
                f"sha256={got[:8] if got else '—'}==事件{d.get('sha8')} 命名空间={ok_ns}",
                "nlink>1 或目录内多文件 = ic() 会被判交付失败；sha 不符 = 回写内容与事件不一致")

        hb = [e for e in pev if e["msg"] == "heartbeat"]
        hbf = max((int((e.get("data") or {}).get("backfilled") or 0) for e in hb), default=0)
        chk(OK if hbf >= 1 else WARN, "心跳里的回写计数",
            f"heartbeat×{len(hb)}，backfilled 峰值={hbf}，"
            f"requests={(hb[-1].get('data') or {}).get('requests') if hb else '—'}",
            "backfilled=0 但产物已落盘 = 该 attempt 命中了 BACKFILLED 之外的路径（重启后靠文件存在性兜底）"
            if hbf == 0 else "")

        h = sha256_file(tgt) if tgt and os.path.isfile(tgt) else None
        echo = None
        if h:
            size = os.path.getsize(tgt)
            for c in glob.glob(os.path.join(PROJECT_RES, "*")):
                try:
                    if os.path.getsize(c) == size and sha256_file(c) == h:
                        echo = c
                        break
                except OSError:
                    continue
        chk(OK if echo else WARN, "成片回流到项目 resources",
            (echo or f"{PROJECT_RES.rsplit('/', 1)[0]}/*/resources 下没有同 sha256 的副本"),
            "" if echo else "交付未跑（主进程不认 outputs 里的原件）；或项目/账户目录换了，见 status --json")

    icon = {OK: "✅", WARN: "⚠️ ", ERR: "❌", INFO: "ℹ️ "}
    if args.json:
        print(json.dumps({"since": args.since, "attempt": (subj or {}).get("ordinal"),
                          "result": res}, ensure_ascii=False, indent=2))
    else:
        a = (subj or {}).get("ordinal")
        print(f"H3 通路 1 冒烟判定 · attempt #{a if a else '—'} · 窗口 {args.since} · "
              f"{time.strftime('%m-%d %H:%M')}")
        print("─" * 96)
        for d in res:
            print(f"{icon[d['level']]} {d['check']:<28} {d['detail']}")
            if d["hint"]:
                print(f"   ↳ {d['hint']}")
        bad = sum(1 for d in res if d["level"] == ERR)
        print("─" * 96)
        print(("✅ 冒烟通过" if not bad else f"❌ 冒烟失败：{bad} 项断言不成立")
              + f"（{sum(1 for d in res if d['level'] == WARN)} 项提醒）· 只读，未改任何东西")
    return 1 if any(d["level"] == ERR for d in res) else 0


# ───────────────────────── 可重放的生成（§9：把「点画布提交一次生成」脚本化）
# 只做一件事：把提示词贴进画布 Agent 的输入框并按 Return —— 不 spawn shim、不碰远端、
# 不改 workflow，产物链与人工点一次完全一样（attempt #17 就是这么提交的）。
#
# 为什么拆成 dump → 选择 → submit 三步：「选哪个输入框」是这套里最容易错的判定
# （首页也有一个 compose 区，还带「发送」按钮），所以枚举交给 AppleScript，
# 选择规则留在 Python 里，可测、可复算。两步之间隔了几秒，React 树可能重排，
# 所以 submit 会先核对 class + 坐标，对不上就绝不写、绝不按 Return。
#
# AppleScript 的代价是每个属性一次 Apple Event：整窗枚举实测 5–14 s（`entire contents`
# 要 19–36 s，因为它对每个元素都取全部属性）。

AX_PROC = "LibTV Desktop"           # 补丁副本的主进程名（Contents/MacOS/LibTV Desktop）
DEFAULT_PROMPT = ("用本地 H3 视频生成：一只橘猫在雨夜的霓虹街道上慢步，"
                  "电影感镜头缓慢跟随，湿地面反光")
# 提示词里必须出现的令牌。画布 Agent 靠这句话挑「本机 H3」那条工作流；
# 没有它就可能落到云端链路 —— 那是花积分、且不验证这两条通路，所以宁可拒绝。
GENERATE_TOKEN = "本地 H3 视频"
# 画布 Agent 输入框的 AX description；首页那个是「说出你的创意，或者从下方按钮开始创作」
COMPOSER_DESC = "输入 @ 引用节点"
# 脚本落在 /tmp：--dry-run 打印的就是真正执行的那条命令（副本名会漂，这里不会）
AX_DIR = "/tmp"
AX_DUMP = os.path.join(AX_DIR, "h3_generate_dump.applescript")
AX_DUMP_ALL = os.path.join(AX_DIR, "h3_generate_dump_all.applescript")
AX_SUBMIT = os.path.join(AX_DIR, "h3_generate_submit.applescript")
AX_PROMPT = os.path.join(AX_DIR, "h3_generate_prompt.txt")
# 找不到提交对时的补救件：按名字定位顶部标签页按钮 + 真指针事件点它（AXPress 对 React 无效）
AX_TAB = os.path.join(AX_DIR, "h3_generate_tab.applescript")
AX_CLICK = os.path.join(AX_DIR, "h3_generate_click.js")
AX_KEY_RETURN = os.path.join(AX_DIR, "h3_generate_key_return.js")

AX_CLEAN_SRC = r'''
on clean(s)
  -- TSV 里出现换行或制表符会打乱列，一律压成空格
  set AppleScript's text item delimiters to return
  set t to text items of s
  set AppleScript's text item delimiters to " "
  set t to t as text
  set AppleScript's text item delimiters to linefeed
  set t to text items of t
  set AppleScript's text item delimiters to " "
  set t to t as text
  set AppleScript's text item delimiters to tab
  set t to text items of t
  set AppleScript's text item delimiters to " "
  set t to t as text
  set AppleScript's text item delimiters to ""
  return t
end clean
'''

AX_DUMP_SRC = AX_CLEAN_SRC + r'''
on walk(el, dep, seg, acc)
  tell application "System Events"
    if dep > 24 then return acc
    try
      set kids to UI elements of el
    on error
      return acc
    end try
    set nk to count of kids
    if nk is 0 then return acc
    -- 一次 Apple Event 取回整层属性；逐元素取属性会把整窗枚举推到 30 s 以上
    try
      set ps to properties of every UI element of el
    on error
      set ps to {}
    end try
    repeat with i from 1 to nk
      set p to item i of ps
      set cls to "?"
      try
        set cls to (class of p as text)
      end try
      if cls is "text area" or cls is "text field" or cls is "button" then
        set posi to {-1, -1}
        try
          set posi to position of p
        end try
        set sz to {-1, -1}
        try
          set sz to size of p
        end try
        set en to "?"
        try
          if (enabled of p) then
            set en to "1"
          else
            set en to "0"
          end if
        end try
        set des to ""
        try
          if (description of p) is not missing value then set des to (description of p as text)
        end try
        set val to ""
        try
          if (value of p) is not missing value then set val to (value of p as text)
        end try
        set pre to seg
        if seg is not "" then set pre to seg & "."
        set end of acc to (my clean(cls)) & tab & pre & (i as text) & tab & ((item 1 of posi) as text) & tab & ((item 2 of posi) as text) & tab & ((item 1 of sz) as text) & tab & ((item 2 of sz) as text) & tab & en & tab & (my clean(des)) & tab & (my clean(val))
      end if
      if cls is not "button" and cls is not "text area" and cls is not "checkbox" then
        set pre2 to seg
        if seg is not "" then set pre2 to seg & "."
        my walk(item i of kids, dep + 1, pre2 & (i as text), acc)
      end if
    end repeat
    return acc
  end tell
end walk

on run
  set acc to {}
  tell application "System Events"
    tell process "@PROC@"
      my walk(window 1, 1, "", acc)
    end tell
    set AppleScript's text item delimiters to linefeed
    set s to acc as text
    set AppleScript's text item delimiters to ""
  end tell
  return s
end run
'''

# 快速 walk 依赖 UI elements 逐层可达；某些 React 版本会漏节点。整窗枚举慢一些，
# 但能看到嵌套的发送按钮。e<N> 是 entire contents 的下标，submit 会重新核 class/几何。
AX_DUMP_ALL_SRC = AX_CLEAN_SRC + r'''
on run
  set acc to {}
  tell application "System Events"
    tell process "@PROC@"
      set els to entire contents of window 1
      repeat with i from 1 to (count of els)
        set p to item i of els
        set cls to "?"
        try
          set cls to (class of p as text)
        end try
        if cls is "text area" or cls is "text field" or cls is "button" then
          set posi to {-1, -1}
          try
            set posi to position of p
          end try
          set sz to {-1, -1}
          try
            set sz to size of p
          end try
          set en to "?"
          try
            if (enabled of p) then
              set en to "1"
            else
              set en to "0"
            end if
          end try
          set des to ""
          try
            if (description of p) is not missing value then set des to (description of p as text)
          end try
          set val to ""
          try
            if (value of p) is not missing value then set val to (value of p as text)
          end try
          set end of acc to (my clean(cls)) & tab & "e" & (i as text) & tab & ((item 1 of posi) as text) & tab & ((item 2 of posi) as text) & tab & ((item 1 of sz) as text) & tab & ((item 2 of sz) as text) & tab & en & tab & (my clean(des)) & tab & (my clean(val))
        end if
      end repeat
    end tell
    set AppleScript's text item delimiters to linefeed
    set s to acc as text
    set AppleScript's text item delimiters to ""
  end tell
  return s
end run
'''

AX_SUBMIT_SRC = r'''
on minOf(a, b)
  if a < b then return a
  return b
end minOf

on clean(s)
  set AppleScript's text item delimiters to return
  set t to text items of s
  set AppleScript's text item delimiters to " "
  set t to t as text
  set AppleScript's text item delimiters to linefeed
  set t to text items of t
  set AppleScript's text item delimiters to " "
  set t to t as text
  set AppleScript's text item delimiters to tab
  set t to text items of t
  set AppleScript's text item delimiters to " "
  set t to t as text
  set AppleScript's text item delimiters to ""
  return t
end clean

on elemAt(idxs)
  tell application "System Events"
    set e to window 1 of process "@PROC@"
    repeat with i in idxs
      set e to item (contents of i) of (UI elements of e)
    end repeat
    return e
  end tell
end elemAt

on elemAtPath(s)
  if s starts with "e" then
    tell application "System Events"
      tell process "@PROC@"
        set n to (text 2 thru -1 of s) as integer
        return item n of (entire contents of window 1)
      end tell
    end tell
  end if
  return my elemAt(my idxOf(s))
end elemAtPath

on idxOf(s)
  set AppleScript's text item delimiters to "."
  set parts to text items of s
  set AppleScript's text item delimiters to ""
  set out to {}
  repeat with p in parts
    set end of out to (contents of p) as integer
  end repeat
  return out
end idxOf

on run argv
  -- argv: 1=输入框路径 2=期望 class 3..6=x y w h 7=提示词文件 8=「发送」按钮路径
  set probe to my elemAtPath(item 1 of argv)

  set fh to open for access (POSIX file (item 7 of argv))
  set txt to read fh as «class utf8»
  close access fh
  repeat while txt ends with linefeed
    set txt to text 1 thru -2 of txt
  end repeat
  if (count of txt) is 0 then return "ERR empty_prompt"
  set needle to text 1 thru (my minOf(24, (count of txt))) of txt

  tell application "System Events"
    tell process "@PROC@"
      -- 闸：dump 与 submit 是两次进程，树可能已重排；class 与坐标对不上就绝不写、绝不按 Return
      set cls to "?"
      try
        set cls to (class of probe as text)
      end try
      if cls is not (item 2 of argv) then return "ERR class=" & cls & " want=" & (item 2 of argv)
      set posi to position of probe
      set sizi to size of probe
      -- 逐维按整数比：`&` 拼整数时 AppleScript 会拼成 list，字符串比较必假（第一次真跑就是这么误判的）
      set gx to (item 1 of posi) as integer
      set gy to (item 2 of posi) as integer
      set gw to (item 1 of sizi) as integer
      set gh to (item 2 of sizi) as integer
      set ex to (item 3 of argv) as integer
      set ey to (item 4 of argv) as integer
      set ew to (item 5 of argv) as integer
      set eh to (item 6 of argv) as integer
      if gx is not ex or gy is not ey or gw is not ew or gh is not eh then return "ERR geom=" & gx & "," & gy & " " & gw & "x" & gh & " want " & ex & "," & ey & " " & ew & "x" & eh

      set frontmost to true
      delay 0.5
      try
        set focused of probe to true
      end try
      delay 1
      set f to "no"
      try
        if (focused of probe) then set f to "yes"
      end try
      if f is not "yes" then return "ERR not_focused"

      -- 剪贴板粘贴而不是 set value：set value 会整段替换内容，把输入框里的 @节点 mention 压成纯文本；
      -- 粘贴走编辑器原生的输入路径，与真人一致。
      set saved to ""
      set hadClip to false
      try
        set saved to the clipboard
        set hadClip to true
      end try
      set the clipboard to txt
      keystroke "v" using {command down}
      delay 2
      set v1 to ""
      try
        if (value of probe) is not missing value then set v1 to (value of probe as text)
      end try
      if v1 does not contain needle then
        if hadClip then
          try
            set the clipboard to saved
          end try
        end if
        return "ERR paste_missing val=" & (my clean(v1))
      end if

      -- 贴完再看「发送」：输入框空时它必然是灰的，贴上了还灰就说明这次点不出去；
      -- 顺手记下它的几何，Return 失灵时 Python 侧用 CGEvent 真点这个中心兜底。
      set sendState to "unverified"
      set sendGeom to ""
      try
        set sEl to my elemAtPath(item 8 of argv)
        if ((class of sEl as text) is "button") and ((description of sEl) is "发送") then
          set sp to position of sEl
          set ss to size of sEl
          set sendGeom to ((item 1 of sp) as text) & "," & ((item 2 of sp) as text) & "," & ((item 1 of ss) as text) & "," & ((item 2 of ss) as text)
          if (enabled of sEl) then
            set sendState to "enabled"
          else
            set sendState to "disabled"
          end if
        end if
      end try
      if sendState is "disabled" then
        if hadClip then
          try
            set the clipboard to saved
          end try
        end if
        -- 不清空输入框：set value 会压碎 mention；留着让人能自己按 Return 收尾
        return "ERR send_disabled_after_paste val=" & (my clean(v1))
      end if

      -- 提交先按 Return（≤1.1.22 实测有效）；v1.1.23 起 AX key code 不再触发，
      -- cleared=no 时由 Python 侧走 CGEvent 兜底，所以这里把 sendGeom 一起报出去。
      key code 36
      delay 2
      set v2 to ""
      try
        if (value of probe) is not missing value then set v2 to (value of probe as text)
      end try
      if hadClip then
        try
          set the clipboard to saved
        end try
      end if
      set cleared to "no"
      if (count of v2) < (count of v1) then set cleared to "yes"
      return "OK focused=yes pasted=yes send=" & sendState & " cleared=" & cleared & " sendGeom=" & sendGeom & " val_after=" & (my clean(v2))
    end tell
  end tell
end run
'''


def ax_src(body: str) -> str:
    return body.strip("\n").replace("@PROC@", AX_PROC)


def run_osascript(path: str, argv: list[str] | None = None,
                  timeout: float = 180.0, js: bool = False) -> tuple[int, str]:
    cmd = ["/usr/bin/osascript"] + (["-l", "JavaScript"] if js else []) + [path] + list(argv or [])
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return 124, f"osascript 超时（{timeout} s）：{' '.join(shlex.quote(x) for x in cmd)}"
    # 只去换行，不能 strip 空白：最后一行 value 为空时，尾 tab 本身就是第 9 列。
    out = (p.stdout or "").strip("\r\n")
    if p.returncode:
        return p.returncode, out or (p.stderr or "").strip()
    return 0, out


def ax_rows(out: str) -> list[dict]:
    """AX dump 的 TSV → 元素表（列数不对的行直接丢，宁可少看不好看）。"""
    rows: list[dict] = []
    for ln in out.splitlines():
        f = ln.split("\t")
        if len(f) != 9:
            continue
        try:
            x, y, w, h = (int(f[i]) for i in (2, 3, 4, 5))
        except ValueError:
            continue
        rows.append({"class": f[0], "path": f[1], "x": x, "y": y, "w": w, "h": h,
                     "enabled": f[6] == "1", "description": f[7], "value": f[8]})
    return rows


def pick_composers(rows: list[dict], token: str = COMPOSER_DESC, slack: int = 120) -> list[dict]:
    """提交对 = 描述含 token 的输入框 + 它右下方 slack px 内的「发送」按钮。

    描述令牌是硬条件：首页那个 compose 区几何上也能配到自己的「发送」，只看几何会选错。
    这里**不要求**「发送」已启用 —— 空的输入框按钮必然是灰的，启用发生在贴进文本之后；
    真正的闸在 submit 里（贴上了才按 Return），并按台账确认这次提交有没有落地。
    """
    hits: list[dict] = []
    for r in rows:
        if r["class"] not in ("text area", "text field"):
            continue
        if token and token not in (r.get("description") or ""):
            continue
        near = [b for b in rows
                if b["class"] == "button" and (b.get("description") or "") == "发送"
                and r["x"] - 20 <= b["x"] <= r["x"] + r["w"] + slack
                and r["y"] - 20 <= b["y"] <= r["y"] + r["h"] + slack]
        if near:
            hit = dict(r)
            hit["send"] = near[0]["path"]
            hit["send_enabled"] = near[0]["enabled"]
            hits.append(hit)
    return hits


AX_TAB_SRC = r'''
on walk(el, dep, acc, tok)
  tell application "System Events"
    if dep > 26 then return acc
    try
      set kids to UI elements of el
    on error
      return acc
    end try
    repeat with k in kids
      try
        set dsc to ""
        try
          if (description of k) is not missing value then set dsc to (description of k as text)
        end try
        if dsc is "" then
          try
            if (title of k) is not missing value then set dsc to (title of k as text)
          end try
        end if
        if dsc contains tok then
          set ps to position of k
          set sz to size of k
          -- 标签页只在窗口顶部；限 y 免得误命中正文里的同名文字
          if (item 2 of ps) < 260 and (item 1 of sz) > 8 and (item 2 of sz) > 8 then
            set end of acc to ((class of k as text) & tab & ((item 1 of ps) as text) & tab & ((item 2 of ps) as text) & tab & ((item 1 of sz) as text) & tab & ((item 2 of sz) as text) & tab & dsc)
          end if
        end if
      end try
      my walk(k, dep + 1, acc, tok)
    end repeat
    return acc
  end tell
end walk

on run argv
  set acc to {}
  tell application "System Events"
    tell process "@PROC@"
      my walk(window 1, 1, acc, item 1 of argv)
    end tell
    set AppleScript's text item delimiters to linefeed
    set s to acc as text
    set AppleScript's text item delimiters to ""
  end tell
  return s
end run
'''

# React 组件只认 CGEvent（AXPress / AXPick / 写 AXSelected 实测都「成功」但视图不变）
AX_CLICK_SRC = r'''
ObjC.import('CoreGraphics');
ObjC.import('Foundation');
function run(argv) {
  var x = parseFloat(argv[0]), y = parseFloat(argv[1]);
  var mv = $.CGEventCreateMouseEvent(null, $.kCGEventMouseMoved, $.CGPointMake(x, y), 0);
  $.CGEventPost($.kCGHIDEventTap, mv);
  $.NSThread.sleepForTimeInterval(0.2);
  var dn = $.CGEventCreateMouseEvent(null, $.kCGEventLeftMouseDown, $.CGPointMake(x, y), $.kCGMouseButtonLeft);
  var up = $.CGEventCreateMouseEvent(null, $.kCGEventLeftMouseUp, $.CGPointMake(x, y), $.kCGMouseButtonLeft);
  $.CGEventPost($.kCGHIDEventTap, dn);
  $.NSThread.sleepForTimeInterval(0.15);
  $.CGEventPost($.kCGHIDEventTap, up);
  return "clicked " + x + "," + y;
}
'''

# Return 兜底件：v1.1.23 起 AX `key code 36` 不再触发提交（粘贴成功、发送已亮，但输入框不清空），
# 而 CGEvent 真指针点「发送」实测有效 —— 与旧版「AXPress 不触发 React onClick、只认 Return」正好反转。
# key-down+key-up 走 HID tap，和真人敲键盘同一条路；按下前再 move 一次，免得鼠标停在别处时空点。
AX_KEY_RETURN_SRC = r'''
ObjC.import('CoreGraphics');
ObjC.import('Foundation');
function run(argv) {
  var k = parseInt(argv[0], 10);
  if (argv.length >= 4) {
    var p = $.CGPointMake(parseFloat(argv[1]), parseFloat(argv[2]));
    $.CGEventPost($.kCGHIDEventTap, $.CGEventCreateMouseEvent(null, $.kCGEventMouseMoved, p, 0));
    $.NSThread.sleepForTimeInterval(0.2);
  }
  var d = $.CGEventCreateKeyboardEvent(null, k, true);
  var u = $.CGEventCreateKeyboardEvent(null, k, false);
  $.CGEventPost($.kCGHIDEventTap, d);
  $.NSThread.sleepForTimeInterval(0.08);
  $.CGEventPost($.kCGHIDEventTap, u);
  return "key " + k;
}
'''


def composer_probe(allow_fallback: bool = True) -> tuple[list[dict], str]:
    """一轮枚举：快速遍历 → 无候选再整窗回退。返回 (候选, 不可重试的硬错误)。

    硬错误只有一种：快速遍历本身失败（没授权 / System Events 起不来）—— 重试也不会变。
    整窗回退失败不是硬错误，只说明这轮没看到候选。
    allow_fallback=False 用于窗口快用完时：`entire contents` 要 19–36 s（实测更深可到 100 s+），
    别在只剩几秒时再启动一趟整窗枚举。
    """
    rc, out = run_osascript(AX_DUMP)
    if rc:
        return [], f"AX 枚举失败（exit {rc}）：{out}"
    cands = pick_composers(ax_rows(out))
    if cands:
        return cands, ""
    if not allow_fallback:
        return [], ""
    rc2, out2 = run_osascript(AX_DUMP_ALL, timeout=240.0)
    if rc2:
        print(f"↳ 整窗枚举回退失败（exit {rc2}）：{out2[:200]}")
        return [], ""
    return pick_composers(ax_rows(out2)), ""


def pick_tab_hit(rows: list[list[str]], token: str) -> tuple[list[str] | None, list[str]]:
    """从标签区候选里挑真正要点的那个，返回 (选中, 被排掉的候选)。

    标签条上还有「关闭 X」「新建项目」—— 点错就是关掉项目或弹菜单，必须先排掉；
    剩下的里优先完全同名，其次 button（group 是整条标签栏的容器，只作兜底）。
    """
    skip = ("关闭", "新建")
    keep, dropped = [], []
    for r in rows:
        desc = r[5] if len(r) >= 6 else ""
        if len(r) >= 6 and not any(p in desc for p in skip):
            keep.append(r)
        else:
            dropped.append(r)
    tok = (token or "").strip()
    for want in ((lambda r: r[5].strip() == tok), (lambda r: "button" in r[0])):
        hit = next((r for r in keep if want(r)), None)
        if hit:
            return hit, dropped
    return (keep[0], dropped) if keep else (None, dropped)


def click_tab(token: str) -> str:
    """按名字找顶部标签页元素，并用 HID tap 真点它一次（切到项目画布用）。"""
    with open(AX_TAB, "w", encoding="utf-8") as fh:
        fh.write(ax_src(AX_TAB_SRC))
    rc, out = run_osascript(AX_TAB, [token], timeout=180.0)
    if rc:
        return f"标签页定位失败（exit {rc}）：{out[:200]}"
    rows = [ln.split("\t") for ln in out.splitlines() if ln.strip()]
    hit, dropped = pick_tab_hit(rows, token)
    if hit is None:
        return (f"顶部标签区（y<260）没有可点的「{token}」标签"
                + (f"（含「{token}」的 {len(rows)} 个候选都被排掉：关闭/新建类控件）" if rows else ""))
    cls, x, y, w, h = hit[0], int(hit[1]), int(hit[2]), int(hit[3]), int(hit[4])
    cx, cy = x + w // 2, y + h // 2
    with open(AX_CLICK, "w", encoding="utf-8") as fh:
        fh.write(AX_CLICK_SRC)
    rc2, out2 = run_osascript(AX_CLICK, [str(cx), str(cy)], js=True, timeout=60.0)
    if rc2:
        return f"点击失败（exit {rc2}）：{out2[:200]}"
    note = f"，排掉 {len(dropped)} 个（关闭/新建类）" if dropped else ""
    return f"已点标签 {cls}「{hit[5]}」中心 {cx},{cy}{note}"


def discover_composers(timeout: float = 0.0, baseline: int = 0,
                       tab: str = "", interval: float = 10.0) -> list[dict]:
    """枚举提交对；找不到就按 timeout 反复重试（画布那块 DOM 只在项目标签页被真指针事件激活后才挂进 AX 树）。

    重试闸（#29/#30 的教训）：每一轮先看台账 —— 基线之后已经出现 attempt，就说明上一次提交只是落地慢，
    不是「没找到输入框」；这时候再点一次发送 = 同参数白跑一张卡。只认 ordinal，不按时间戳。
    """
    deadline = time.monotonic() + max(0.0, float(timeout))
    rnd = 1
    while True:
        # 首轮一定允许整窗回退（快速 walk 漏节点是实测过的）；后面几轮只剩几秒就别再启动一趟慢枚举
        cands, hard = composer_probe(rnd == 1 or deadline - time.monotonic() > 30)
        if hard:
            raise Refused(f"{hard}\nosascript 需要「辅助功能」授权；System Events 起不来也是这个 exit")
        if cands:
            if rnd > 1:
                print(f"↳ 第 {rnd} 轮枚举到 {len(cands)} 个提交对")
            return cands
        na = new_attempts(task_rows(400), baseline)
        if na:
            o = ordinal_of(na[-1])
            raise Refused(f"枚举不到输入框，但台账已经出现 #{o}（{na[-1].get('phase')}）——"
                          "上一次提交只是落地慢，**别再重试**（重试 = 同参数再点一次发送）。\n"
                          f"  追它：python3 ctl.py tail --src shim,main --attempt {o} --follow\n"
                          f"  判定：python3 ctl.py smoke --attempt {o} --since 30m")
        left = deadline - time.monotonic()
        if left <= 0:
            break
        if tab:
            print(f"↳ 第 {rnd} 轮没找到提交对；{click_tab(tab)}")
            left -= 1.0
        time.sleep(min(interval, max(1.0, left)))
        rnd += 1
    raise Refused(f"没找到画布 Agent 输入框（描述含「{COMPOSER_DESC}」，右下方带「发送」按钮）"
                  "\n  多半是：项目没打开 / 当前在首页 / 画布里那个输入框被折叠了。"
                  "打开项目画布再跑，或给 --tab <项目标签页名> 让我用真指针事件切过去；"
                  "`ctl status` 确认副本还在。"
                  f"\n  重试窗口 {timeout:.0f} s（--find-timeout），共枚举 {rnd} 轮；"
                  f"提交与否只认台账 ordinal > {baseline}")


def ordinal_of(r: dict) -> int:
    try:
        return int(r.get("ordinal"))
    except (TypeError, ValueError):
        return -1


def new_attempts(rows: list[dict], baseline: int) -> list[dict]:
    """基线之后出现的 attempt —— 台账按 ordinal 认，不按时间（时间戳会并列）。"""
    return sorted([r for r in rows if ordinal_of(r) > baseline], key=ordinal_of)


def gen_outcome(row: dict | None, timed_out: bool) -> tuple[int, str, str]:
    """提交之后的判定（exit, 结论, 下一步）。契约级的判定在 `ctl smoke`，这里只管「这次点出去了吗」。"""
    if row is None:
        return 1, "提交后台账里没有新 attempt", \
            "画布 Agent 可能在反问或拒绝（要新建节点、参考素材不在画布上），不是慢；" \
            "看截图 + `ctl tail --src main --follow`，**别直接重跑**（先 `ctl status` 认 ordinal）"
    o, ph = row.get("ordinal"), row.get("phase")
    if timed_out and ph not in TERMINAL:
        return 1, f"attempt #{o} 到 --wait 窗口结束仍是 {ph}（{row.get('stage')} {row.get('progress')}%）", \
            f"继续等：python3 ctl.py tail --src shim,main --attempt {o} --follow；" \
            "远端显存紧时会排队，别在 running 时动运行体"
    ok = ph == "succeeded" and bool(row.get("delivered"))
    nxt = f"python3 ctl.py smoke --attempt {o} --since 30m"
    if not ok:
        return 1, f"attempt #{o} phase={ph} reason={row.get('terminalReason')} " \
                  f"delivered={bool(row.get('delivered'))}", \
            f"`ctl explain --attempt {o}` 看根因候选；契约判定：{nxt}"
    return 0, f"attempt #{o} phase={ph} delivered=True namespace={str(row.get('namespace'))[:8]}", \
        f"契约判定：{nxt}"


def send_geom_center(out: str) -> tuple[int, int] | None:
    """从 submit 的 OK 行解析 sendGeom=x,y,w,h，返回「发送」按钮中心；缺失/非法 → None。"""
    m = re.search(r"sendGeom=(\d+),(\d+),(\d+),(\d+)", out or "")
    if not m:
        return None
    x, y, w, h = (int(v) for v in m.groups())
    if w <= 0 or h <= 0:
        return None
    return x + w // 2, y + h // 2


def real_key_return(x: int, y: int) -> bool:
    """CGEvent 真键盘 Return（HID tap），走和真人敲键盘同一条路。"""
    with open(AX_KEY_RETURN, "w", encoding="utf-8") as fh:
        fh.write(AX_KEY_RETURN_SRC)
    rc, _ = run_osascript(AX_KEY_RETURN, ["36", str(x), str(y)], js=True, timeout=60.0)
    return rc == 0


def submit_landed(baseline: int, budget: float = 12.0, interval: float = 2.0) -> dict | None:
    """提交是否落地只认台账：budget 秒内轮询到 ordinal > baseline 的 attempt 就返回它，否则 None。"""
    t0 = time.time()
    while True:
        na = new_attempts(task_rows(400), baseline)
        if na:
            return na[-1]
        left = t0 + budget - time.time()
        if left <= 0:
            return None
        time.sleep(min(interval, left))


def do_generate(args) -> int:
    prompt = (args.prompt or "").strip()
    if not prompt:
        raise Refused("--prompt 为空 → 没有可提交的内容")
    if args.require and args.require not in prompt:
        raise Refused(f"提示词里没有「{args.require}」→ 拒绝提交：画布 Agent 可能落到云端链路"
                      "（花积分，且不验证这两条通路）。确认要走云端就 --require ''")
    # 与所有写操作同一个闸：已有 attempt 在跑就别再点一次（并行多 attempt 未验证，§11.2）。
    # --allow-parallel 就是 §11.2 的验收入口：放行之后，每个 ordinal 必须各自过 smoke。
    if args.allow_parallel:
        print(f"⚠️ --allow-parallel：{len(running_tasks())} 个 attempt 未落终态仍提交"
              "（§11.2 验收）；跑完对两个 ordinal 分别 `ctl smoke --attempt N`")
    else:
        assert_no_running("generate")
    bs = bundles()
    act = active_bundle(bs)
    if not act or not act["pids"]:
        raise Refused("/tmp 下没有正在跑的补丁副本 → 先 python3 ctl.py launch"
                      + (f"（{os.path.basename(act['path'])} 存在但没在跑）" if act else ""))
    rows = task_rows(400)
    baseline = max([ordinal_of(r) for r in rows] or [0])
    ups = []
    cluster = upstream_cluster()
    with ThreadPoolExecutor(max_workers=len(cluster)) as ex:
        ups = list(ex.map(lambda hp: system_stats(*hp), cluster))
    best = max([max([g["vram_free_gb"] for g in u["gpus"]], default=0.0) for u in ups if u["up"]],
               default=0.0)

    dump_cmd = f"/usr/bin/osascript {AX_DUMP}"
    dump_all_cmd = f"/usr/bin/osascript {AX_DUMP_ALL}"
    submit_tmpl = (f"/usr/bin/osascript {AX_SUBMIT} <path> <class> <x> <y> <w> <h> "
                   f"{AX_PROMPT} <send path>")
    if args.dry_run or args.json:
        plan = [{"cmd": dump_cmd, "why": f"枚举画布窗口的输入框与按钮（只读，实测 5–14 s）；"
                                         f"无候选时最多重试 {args.find_timeout} s（--find-timeout），"
                                         f"每轮重试前先确认台账没有 > #{baseline} 的 attempt"},
                {"cmd": dump_all_cmd, "why": "仅快速枚举无候选时执行；entire contents 整窗回退（e<N> 路径）"}]
        if args.tab:
            plan.append({"cmd": f"/usr/bin/osascript {AX_TAB} {shlex.quote(args.tab)} && "
                                f"/usr/bin/osascript -l JavaScript {AX_CLICK} <cx> <cy>",
                         "why": "枚举不到时按名字找顶部标签页并用 CGEvent 真点一次"
                                "（标签是 React 组件，AXPress/AXPick/AXSelected 都不生效）"})
        plan += [{"cmd": submit_tmpl, "why": "粘贴提示词并按 Return；class 与坐标对不上就中止，不会按 Return。"
                    "Return 后 cleared=no（v1.1.23 起 AX key code 失灵）→ 按台账确认后依次兜底："
                    "CGEvent 真键盘 Return、真指针点「发送」中心"},
                 {"cmd": f"轮询 {TASKS}/*.json 取 ordinal > {baseline}",
                  "why": "新 attempt 的权威信号是台账，不是截图"}]
        return run_plan(plan, bool(args.dry_run), args.json)

    with open(AX_DUMP, "w", encoding="utf-8") as fh:
        fh.write(ax_src(AX_DUMP_SRC))
    with open(AX_DUMP_ALL, "w", encoding="utf-8") as fh:
        fh.write(ax_src(AX_DUMP_ALL_SRC))
    with open(AX_SUBMIT, "w", encoding="utf-8") as fh:
        fh.write(ax_src(AX_SUBMIT_SRC))
    mp = managed_pids()
    print(f"副本={os.path.basename(act['path'])}（pid {', '.join(map(str, act['pids']))}）· "
          f"shim={'在跑 pid ' + ','.join(map(str, mp)) if mp else '没起（提交时主进程会 spawn）'} · "
          f"基线 attempt=#{baseline} · 远端最大空闲显存={best:.1f} GB")
    if best and best < 4.0:
        print("⚠️  三张 4090 空闲显存都 < 4 GB，这次大概会排队或 OOM（LibTV-DESIGN §7）")

    cands = discover_composers(timeout=args.find_timeout, baseline=baseline, tab=args.tab)
    if len(cands) > 1:
        raise Refused("候选输入框不止一个，提交目标有歧义："
                      + "; ".join(f"{c['path']} @{c['x']},{c['y']} {c['w']}x{c['h']}" for c in cands))
    c = cands[0]
    with open(AX_PROMPT, "w", encoding="utf-8") as fh:
        fh.write(prompt)
    submit_cmd = " ".join([f"/usr/bin/osascript {AX_SUBMIT}", shlex.quote(c["path"]),
                           shlex.quote(c["class"]), str(c["x"]), str(c["y"]),
                           str(c["w"]), str(c["h"]), AX_PROMPT, shlex.quote(c["send"])])
    print(f"输入框 {c['class']} @{c['x']},{c['y']} {c['w']}x{c['h']} path={c['path']} "
          f"· 发送={c['send']}（枚举时{'已启用' if c['send_enabled'] else '灰的：贴上台词才会亮'}）")
    print(f"  $ {submit_cmd}")
    rc, out = run_osascript(AX_SUBMIT, [c["path"], c["class"], str(c["x"]), str(c["y"]),
                                        str(c["w"]), str(c["h"]), AX_PROMPT, c["send"]])
    if rc or not out.startswith("OK"):
        raise Refused(f"提交未完成（exit {rc}）：{out}\n"
                      "ERR 分支都在按 Return 之前退出，所以没有第二次提交；按提示修好再跑")
    print(f"  {out}")

    subj: dict | None = None
    cleared = " cleared=yes " in f" {out} "
    if not cleared:
        # v1.1.23 起 AX key code 36 不再触发提交（粘贴成功、发送已亮，但输入框不清空）。
        # 兜底顺序保守：先台账确认 Return 只是落地慢 → 再 CGEvent 真键盘 Return →
        # 最后才真指针点「发送」中心。每步之后都查台账，绝不盲连点。
        center = send_geom_center(out)
        if center is None:
            raise Refused("Return 后输入框未清空，且拿不到「发送」按钮几何，无法兜底。\n"
                          "手动在画布按一次 Return 收尾，再 `ctl status` 认 ordinal。")
        cx, cy = center
        subj = submit_landed(baseline, budget=8.0)
        if subj is None:
            print(f"↳ AX Return 未落地（cleared=no），CGEvent 真键盘 Return @鼠标移回 {cx},{cy}")
            if real_key_return(cx, cy):
                subj = submit_landed(baseline)
        if subj is None:
            print(f"↳ 真键盘 Return 仍未落地，真指针点击「发送」中心 {cx},{cy}")
            with open(AX_CLICK, "w", encoding="utf-8") as fh:
                fh.write(AX_CLICK_SRC)
            rc2, _ = run_osascript(AX_CLICK, [str(cx), str(cy)], js=True, timeout=60.0)
            if rc2:
                raise Refused(f"真指针点击失败（exit {rc2}）且台账无 > #{baseline} 的 attempt；"
                              "手动点一次「发送」收尾，别再重跑 generate（先 `ctl status` 认 ordinal）")
            subj = submit_landed(baseline)
        if subj is None:
            raise Refused(f"三种提交方式（AX Return / 真键盘 Return / 真指针点击 @{cx},{cy}）"
                          f"都没让台账出现 > #{baseline} 的 attempt —— 画布 Agent 大概率在反问或拒绝，"
                          "不是提交通道失灵。看窗口现场再决定，别盲重跑。")
        print(f"↳ 兜底提交已落地（台账确认）")
        # 文本还留在输入框里（没被 Return 清空），点完可能追加进对话；截图留证让人工核对
        subprocess.run(["screencapture", "-x",
                        f"-R{c['x'] - 40},{c['y'] - 80},{c['w'] + 80},{c['h'] + 200}",
                        os.path.join(AX_DIR, "h3_generate_fallback.png")], capture_output=True)
        print(f"   ↳ 输入框区域截图 → {AX_DIR}/h3_generate_fallback.png（确认只提交了一次）")

    t0 = time.time()
    while subj is None and time.time() - t0 < args.appear:
        na = new_attempts(task_rows(400), baseline)
        if na:
            subj = na[-1]
            break
        time.sleep(2)
    if subj is None:
        shot = os.path.join(AX_DIR, "h3_generate_timeout.png")
        subprocess.run(["screencapture", "-x",
                        f"-R{c['x'] - 40},{c['y'] - 60},{c['w'] + 80},{c['h'] + 160}", shot],
                       capture_output=True)
        print(f"❌ {args.appear} s 内台账没出现 > #{baseline} 的 attempt；输入框区域截图 → {shot}\n"
              f"   多半是画布 Agent 在反问或拒绝（比如要新建节点、说参考素材不在画布上）——"
              "它没提交，不是慢。\n"
              f"   别直接重跑：先 `ctl status` 认 ordinal（> {baseline} 才算这次），"
              "再决定改提示词还是让它新建节点",
              file=sys.stderr)
        return 1
    print(f"新 attempt #{subj.get('ordinal')} phase={subj.get('phase')} "
          f"stage={subj.get('stage')} progress={subj.get('progress')}%")
    if args.no_wait:
        return 0
    timed_out = True
    until = time.time() + args.wait
    last = ""
    while time.time() < until:
        cur = next((r for r in task_rows(400) if ordinal_of(r) == ordinal_of(subj)), subj)
        line = f"#{cur.get('ordinal')} {cur.get('phase')} {cur.get('stage')} {cur.get('progress')}%"
        if line != last:
            print(f"  {time.strftime('%H:%M:%S')} {line}")
            last = line
        # `succeeded` 与 `deliveredAtMs` 之间会差几秒（交付是台账的最后一笔）：
        # 终态一到就判定会把成功读成失败（attempt #19 实测 18:24:13 succeeded → 18:24:2x delivered）
        if cur.get("phase") in TERMINAL and (
                cur.get("phase") != "succeeded" or cur.get("delivered")):
            subj, timed_out = cur, False
            break
        time.sleep(5)
    code, verdict, hint = gen_outcome(subj, timed_out)
    print(("✅ " if code == 0 else "❌ ") + verdict)
    print(f"   ↳ {hint}")
    return code


# ───────────────────────── 展示层（snapshot / tui）
# 只是 doctor / status / tail 已有结构之上的薄壳：三盏灯 + 合流时间线 + 钻取。
# 不新造数据源、不新造日志格式 —— TUI 和 AI 读同一份事件流（§7.1），
# 所以「人在 tui 里看到的」和「AI 用 --json 读到的」必然一致。

MARK = {OK: "✓", WARN: "⚠", ERR: "✗", INFO: "·"}
# 判定严重度排序（check 用的是 OK/WARN/ERR/INFO，跟事件流的 debug/info/warn/error 不是一套词）
LV_ORDER = {OK: 0, INFO: 1, WARN: 2, ERR: 3}
# 两条通路 emitter 的心跳间隔（shim 30 s、proxy 60 s，实测值）；超过 3 个周期没心跳才算 ⚠
HB_EVERY = {"shim": 30.0, "proxy": 60.0}

# 正文里真的画出来的体检项（按 name 前缀，与 render() 的 pick 调用一一对应；
# 「远端 」族另在远端段以显存条 + ⚠ 吃紧 呈现）。底栏的「体检 N ERR / N WARN」统计的是
# doctor 的全部判定，没画出来的那些一旦变 WARN/ERR，屏幕上会只剩一个找不到北的数字 ——
# render() 据此把它们补成摘要行。
TUI_DRAWN_CHECKS = ("当前承载补丁的副本", "产物 == 运行副本", "受管 shim",
                    "通路 2 转发器", "通路 2 常驻服务", "远端 ")

# 终端几行都别让钻取消失：正文至少留 MIN_BODY 行（页眉 + 三盏灯足够认脸），
# 钻取窗口最多 DRILL_H 行；FOOT = 常驻的「分隔线 + 页脚 + 空行」。
MIN_BODY, DRILL_H, FOOT = 6, 11, 3


def undrawn_warns(checks: list[dict]) -> list[dict]:
    """级别 ≥WARN 而正文没画的体检项（按 doctor 原序，别在展示层重排严重度）。"""
    return [c for c in checks
            if c["level"] in (WARN, ERR)
            and not any(c["name"].startswith(p) for p in TUI_DRAWN_CHECKS)]


def pick(checks: list[dict], prefix: str) -> dict:
    for c in checks:
        if c["name"].startswith(prefix):
            return c
    return {"name": prefix, "level": INFO, "detail": "无判定", "hint": ""}


def vbar(free: float, total: float, width: int = 14) -> str:
    n = 0 if total <= 0 else max(0, min(width, round(width * free / total)))
    return "█" * n + "░" * (width - n)


def ago(sec: float) -> str:
    if sec < 90:
        return f"{int(sec)}s"
    if sec < 5400:
        return f"{int(round(sec / 60))}m"
    return f"{sec / 3600:.1f}h"


def dur(sec: float | None) -> str:
    """段时长。③ 段是分钟级，只显示「3m」就看不出 20 秒的差别，所以留到秒。"""
    if sec is None:
        return "—"
    if sec < 10:
        return f"{sec:.1f}s"
    m, r = divmod(int(round(sec)), 60)
    return f"{m}m{r:02d}s" if m else f"{int(round(sec))}s"


def last_msg(evs: list[dict], src: str, msg: str = "heartbeat") -> dict | None:
    for e in reversed(evs):
        if e.get("src") == src and e.get("msg") == msg:
            return e
    return None


# 高频事件会把 prompt / 产物 / 错误挤出最近一页：proxy 一次轮询三条连接事件，
# shim/proxy 每 30/60 s 一次心跳，Design 还有大量静态资源、WS 开关和状态轮询。
# 默认折叠，TUI 里按 n 打开；这是展示过滤，不影响事件流、心跳判定与 CLI tail。
NOISE = {("proxy", "connection.closed"), ("proxy", "connection.opened")}
DESIGN_QUIET_PATHS = {
    "api", "root", "assets", "extensions", "fonts", "internal", "scripts",
    "system_stats", "/system_stats", "user.css", "materialdesignicons.min.css",
}
DESIGN_QUIET_PREFIXES = (
    "/api/assets", "/api/jobs", "/api/experiment", "/api/features",
    "/api/model-manager",
)


def is_noise_event(e: dict) -> bool:
    src, msg = e.get("src"), e.get("msg")
    if (src, msg) in NOISE:
        return True
    if src in ("shim", "proxy") and msg == "heartbeat":
        return True
    if src == "shim":
        # 主进程每 ~2 s 轮询一次 /history、~4 s 一次 /system_stats：它们证明「链路活着」，
        # 但不该占满时间线（③ 段那三分钟里光这两类就 ~140 条）。活性判定仍用它们的**速率**，
        # 折叠只是展示层的事。
        d = e.get("data") or {}
        if msg == "ws.forwarded":
            return True
        if msg == "http.request" and str(d.get("path")) in ("history", "system_stats"):
            try:
                return 200 <= int(d.get("status") or 0) < 300
            except (TypeError, ValueError):
                return False
    if src != "design":
        return False
    if msg in ("ws.open", "ws.closed"):
        return True
    if msg != "http.request":
        return False
    d = e.get("data") or {}
    path = str(d.get("path") or "")
    try:
        status = int(d.get("status") or 0)
    except (TypeError, ValueError):
        status = 0
    return (str(d.get("method", "")).upper() == "GET" and 200 <= status < 400
            and (path in DESIGN_QUIET_PATHS
                 or any(path.startswith(p) for p in DESIGN_QUIET_PREFIXES)))


# ---- 五段视图：一次生成现在走到哪、是不是卡住 --------------------------------
# 为什么要有这块：一次 H3 生成 3 分钟起步，95% 的时间落在「提交 → 远端跑完」之间，
# 而台账的 lastProgressPercent 在提交后 1~23 s 就冻结（LibTV 自己的 /ws 十几秒就关掉）。
# 所以人眼要的「现在」只能从事件流的段边界推：
#   ① 托管启动（台账 createdAt → attestation.sent）    ② 选路提交（→ prompt.submitted）
#   ③ 远端执行（→ history.normalized）                 ④ 产物回传（→ output.backfilled）
#   ⑤ 交付入库（→ 台账 deliveredAtMs）
# 判据只在这里算一次：主屏、明细页（d）、snapshot --json 都读同一个结果。
SEG_KEYS = ("s1", "s2", "s3", "s4", "s5")
SEG_NAME = {"s1": "① 托管启动", "s2": "② 选路提交", "s3": "③ 远端执行",
            "s4": "④ 产物回传", "s5": "⑤ 交付入库"}
# 段终点事件；前面那段没终点时，后面那段只能标成「边界未知」，不假装它是 0 秒
SEG_END = {"s1": ("attestation.sent", "attestation.built"),
           "s2": ("prompt.submitted",),
           "s3": ("history.normalized",),
           "s4": ("output.backfilled",),
           "s5": ("h3-runtime-memory-released",)}
# ①②④⑤ 的预算 (p50, max) 秒：13 次 shim 会话的段配对实测。⑤ 的 max 放宽到 8 s，
# 因为「终态 ≠ 已交付」——台账 deliveredAtMs 本来就比 phase=succeeded 晚几秒。
# 只有 ③ 现算：它占全程 95%，且随档位 / 时长 / 热权重变化，用同类 cohort 的历史跨度。
SEG_BUDGET = {"s1": (2.2, 3.6), "s2": (1.0, 4.1), "s4": (2.8, 11.0), "s5": (1.3, 8.0)}
SEG_STATIC = sum(p for p, _m in SEG_BUDGET.values())    # 全程跨度减掉它 ≈ ③ 的期望
SEG_FAIL_CODES = ("prompt.rejected", "upstream.error", "upstream.unreachable", "remote.error",
                  "output.fetch_failed", "output.backfill_error")
MAIN_FAIL_CODES = ("h3-observation-failed", "h3-observation-abandoned", "h3-recovery")
REMOTE_FRESH = 45.0      # 采样帧最坏隔 ~10 s；超过 45 s 没有 = 这条流上没有活性证据
SEG_BAR = 12
SEG_TAIL = 22        # 说明列宽度：按显示宽度补（不是 ljust 的字符数），否则五段屏与四段屏不同列


def cohort_key(r: dict) -> str:
    return f"{r.get('edition')}·{r.get('capability')}·{'turbo' if r.get('turbo') else 'slow'}"


def _pct(vals: list, q: float) -> float:
    if not vals:
        return 0.0
    return vals[max(0, min(len(vals) - 1, int(round(q * (len(vals) - 1)))))]


def cohort_stats(rows: list[dict]) -> dict:
    """同类 cohort 的历史全程跨度：这是 ③ 段「正常吗」的唯一依据。"""
    spans: dict = {}
    for r in rows:
        if not (r.get("deliveredAtMs") and r.get("createdAtMs")):
            continue
        if str(r.get("phase")) in ("failed", "interrupted", "cancelled", "canceled"):
            continue
        spans.setdefault(cohort_key(r), []).append(
            (r["deliveredAtMs"] - r["createdAtMs"]) / 1000.0)
    out = {}
    for k, vs in spans.items():
        vs.sort()
        out[k] = {"n": len(vs), "min": vs[0], "max": vs[-1], "p50": _pct(vs, 0.5),
                  "p90": _pct(vs, 0.9)}
    return out


def _seg_bounds(evs: list[dict], t0: float, row: dict) -> tuple[dict, dict, dict]:
    """按 SEG_END 顺序找出各段终点；返回 (终点表, 不适用标记, 命中事件)。

    「不适用」只有一种：这次生成没启动 runtime（打开画布时已经起来了、复用在跑的实例）
    —— 那 ① 段本来就不存在，画成 0 秒是假的，画成「复用」才是事实。
    """
    bounds: dict = {}
    hits: dict = {}
    lo = t0
    for k in SEG_KEYS:
        if k == "s5" and row.get("deliveredAtMs"):
            bounds[k] = row["deliveredAtMs"] / 1000.0      # 交付以台账为准，日志只是辅证
            hits[k] = {"msg": "task.delivered", "src": "task", "_t": bounds[k]}
            lo = bounds[k]
            continue
        hit = None
        for e in evs:
            t = e.get("_t") or 0.0
            if t < lo:
                continue
            if e.get("msg") in SEG_END[k]:
                hit = e
                break
        if hit is not None:
            bounds[k] = hit.get("_t") or 0.0
            hits[k] = hit
            lo = bounds[k]
    started = any(e.get("msg") in ("start", "bootstrap") for e in evs)
    na = {"s1": (not started) and ("s1" not in bounds)}
    return bounds, na, hits


def stage_state(s: dict) -> dict | None:
    """当前（或最近一次）生成的五段状态 + 活性证据 + 一行判断。"""
    extra = s.get("extra") or {}
    rows = extra.get("rows") or []
    running = extra.get("running") or []
    if not rows:
        return None
    row = (running or [rows[0]])[0]
    if not row.get("createdAtMs"):
        return None
    t0 = row["createdAtMs"] / 1000.0
    now = s["ts"]
    live = not row.get("deliveredAtMs")
    hi = (row.get("deliveredAtMs") or 0) / 1000.0 + 60.0
    # 判定和排版都要用「这次生成总共花了多久」，先算一处，别在 return 里再写一遍
    total = (now - t0) if live else ((row.get("deliveredAtMs") or 0) / 1000.0 - t0)
    src_evs = s.get("stage_evs") or s.get("all") or s.get("events") or []
    evs = [e for e in src_evs if e.get("src") in ("shim", "main")
           and t0 - 2.0 <= (e.get("_t") or 0.0) <= (now + 5.0 if live else hi)]
    # 一次 attempt 只由一个 shim 会话服务；窗口里混进别的会话（多副本共用 local-h3）时按 sid 收口
    sid = next((e.get("sid") for e in evs if e.get("msg") == "prompt.submitted"), None)
    if sid:
        evs = [e for e in evs if e.get("src") == "main" or e.get("sid") == sid]
    bounds, na, hits = _seg_bounds(evs, t0, row)

    segs: dict = {}
    prev, cur_key = t0, None
    for i, k in enumerate(SEG_KEYS):
        if k in bounds:
            segs[k] = {"state": "done", "el": max(0.0, bounds[k] - prev), "at": bounds[k],
                       "msg": (hits.get(k) or {}).get("msg")}
            prev = bounds[k]
        elif na.get(k):
            segs[k] = {"state": "na", "el": None}
        elif any(kk in bounds for kk in SEG_KEYS[i + 1:]):
            # 边界事件不在窗口里（日志被截断 / 上游没推那条）：这段不谎报 0 秒，
            # 时长并入下一段显示，读的人看得到「边界未知」
            segs[k] = {"state": "hole", "el": None}
        elif cur_key is None:
            segs[k] = {"state": "cur", "el": max(0.0, (now if live else prev) - prev)}
            cur_key = k
        else:
            segs[k] = {"state": "wait", "el": None}

    cohorts = cohort_stats(rows)
    ck = cohort_key(row)
    c = cohorts.get(ck) or {}
    exp = {}
    for k in SEG_KEYS:
        if k == "s3":
            exp[k] = tuple(max(1.0, (c.get(f) or 0.0) - SEG_STATIC) for f in ("p50", "p90", "max")) \
                if c else (0.0, 0.0, 0.0)
        else:
            p50s, mxs = SEG_BUDGET[k]
            exp[k] = (p50s, mxs, mxs)     # 静态段的 p90 就是实测最大值（样本只有 13 次）

    # 心跳证据必须和段边界同源（宽窗）：30m 显示窗经常只装得下次日的尾巴，
    # 用显示窗会让「复盘那次 3 分钟」拿不到它自己的心跳。只认 heartbeat 事件，
    # 否则 hb[-1] 可能是任意 shim 事件，「多久没心跳」和轮询增速都读错。
    hb = [e for e in evs if e.get("src") == "shim" and e.get("msg") == "heartbeat"]
    if not live:
        hb = [e for e in hb if (e.get("_t") or 0) <= hi]
    polls_rate, hb_age = None, None
    if hb:
        hb_age = now - (hb[-1].get("_t") or now)
        if len(hb) >= 2:
            dt = (hb[-1].get("_t") or 0) - (hb[-2].get("_t") or 0)
            dp = ((hb[-1].get("data") or {}).get("history_polls") or 0) - \
                 ((hb[-2].get("data") or {}).get("history_polls") or 0)
            if dt > 0:
                polls_rate = dp / dt
    last = lambda name: next((e for e in reversed(evs) if e.get("msg") == name), None)
    prog, node, stat = last("remote.progress"), last("remote.executing"), last("remote.status")
    probe = [e for e in evs if e.get("msg") in ("ws.probe_open", "ws.probe_closed")]
    # 活性只认**远端推过来的帧**。http.request 是主进程打到 shim 本地的 /history，
    # 它证明链路活着（下面用 polls_rate 说这件事），但不能拿来宣称「远端在跑」。
    # 采样/执行帧 = 那台真的在算；status 帧只给队列快照（queue_remaining），两者分开谈。
    samp_at = max([(e.get("_t") or 0.0) for e in (prog, node) if e] + [0.0])
    remote_at = max([samp_at, (stat.get("_t") or 0.0) if stat else 0.0])
    remote_age = now - remote_at if remote_at else None
    samp_age = now - samp_at if samp_at else None
    fails = [e for e in evs if e.get("msg") in SEG_FAIL_CODES] + \
            [e for e in evs if e.get("src") == "main" and e.get("msg") in MAIN_FAIL_CODES]

    key = cur_key or "s5"
    p50, p90, mx = exp[key]
    el = (segs[key].get("el") or 0.0) if segs[key]["state"] in ("cur", "done") else 0.0
    why, level = "", OK
    if fails:
        f = fails[-1]
        why = f"{f.get('msg')} @ t+{ago((f.get('_t') or t0) - t0)}（{f.get('src')}）"
        level = ERR
    elif key == "s3":
        qr = ((stat or {}).get("data") or {}).get("queue_remaining") or 0
        if samp_age is not None and samp_age <= REMOTE_FRESH:
            v, m = (prog.get("data") or {}).get("value") if prog else None, \
                   (prog.get("data") or {}).get("max") if prog else None
            nd = (node.get("data") or {}).get("node") if node else None
            why = (f"远端在跑：采样 {v}/{m}" if v is not None else "远端在跑：执行中") + \
                  (f" · 节点 {nd}" if nd else f" · 帧 {int(samp_age)}s 前")
            level = OK if el <= p90 else WARN
        elif qr and remote_age is not None and remote_age <= REMOTE_FRESH:
            why = f"远端在排队（queue_remaining={qr}） → 卡的是别人占着这张卡"
            level = WARN
        elif remote_age is not None and remote_age <= REMOTE_FRESH:
            why = f"远端在跑：只有队列帧、没有采样 · 帧 {int(remote_age)}s 前"
            level = OK if el <= p90 else WARN
        elif hb_age is not None and hb_age > 3 * HB_EVERY["shim"]:
            why = f"shim 已 {ago(hb_age)} 没心跳 → 是我方 runtime 失联，不是远端慢"
            level = ERR
        elif polls_rate and polls_rate > 0.2:
            # 轮询只证明 LibTV 还认这个任务（它每 ~2 s 打一次 /history），不证明那台卡在算
            why = f"没有远端进度帧，但 LibTV 还在轮询（{polls_rate:.1f}/s）→ 任务没被放弃，进度没推过来"
            level = WARN if el > p90 else OK
        else:
            why = "无活性证据：既没有远端帧，也没有轮询增长"
            level = ERR if el > mx else WARN
        if el > p90 and level != ERR:
            why += f"；已超同类 p90（{ago(p90)}）"
    elif segs[key]["state"] == "cur":
        why = f"预算 p50 {ago(p50)} / max {ago(mx)}"
        level = WARN if el > p50 else OK
        if el > mx:
            why += " → 超出实测最大值"
            level = ERR
    elif not live:
        # 空闲态：这一屏的价值是事后复盘「上次那 3 分钟花在哪」，以及与同类比正不正常
        done = {k: segs[k]["el"] for k in SEG_KEYS if segs[k]["state"] == "done"}
        worst = max(done, key=lambda k: (done[k] or 0)) if done else None
        if not c:
            why = f"已交付：全程 {dur(total)}（同类 {ck} 没有可比样本）"
        else:
            over = total > c["p90"]
            slow = worst == "s3" and total - c["p50"] > 0.15 * c["p50"]
            why = (f"已交付：全程 {dur(total)} vs 同类 {dur(c['p50'])}"
                   f"（{dur(c['min'])}~{dur(c['max'])}，n={c['n']}）"
                   + (f"；{'慢在' if over else '大头在'} {SEG_NAME['s3']}" if slow else ""))
        level = OK if not c or total <= c["p90"] else WARN
    return {"ordinal": row.get("ordinal"), "attemptId": row.get("attemptId"),
            "phase": row.get("phase"), "cohort": ck, "stats": c, "live": live,
            "t0": t0, "now": now, "segs": segs, "exp": exp, "cur": cur_key, "hits": hits,
            "row": {kk: row.get(kk) for kk in ("attemptId", "ordinal", "phase", "namespace",
                                               "runtimeGeneration", "progress", "stage",
                                               "progressAtMs", "createdAtMs", "deliveredAtMs",
                                               "terminalReason")},
            "prog": prog, "node": node, "stat": stat, "probe": probe, "hb": hb[-1] if hb else None,
            "hb_age": hb_age, "polls_rate": polls_rate, "fails": fails,
            "key": key, "why": why, "level": level, "na": na, "events": evs,
            "total": total}


def seg_bar(el: float | None, p50: float, width: int = SEG_BAR) -> str:
    """条形不是完成度，是「已用时 ÷ 同类 p50」：填满 = 已经花掉一整期预算。

    ③ 段用同类 cohort（档位·能力·Turbo）的历史 p50；①②④⑤ 用各自的实测预算。
    """
    if el is None or p50 <= 0:
        return "░" * width
    if el > p50:
        return "▓" * width
    n = max(0, min(width, int(round(width * el / p50))))
    return "█" * n + "░" * (width - n)


def stage_lines(st: dict, w: int, detail: bool = False) -> list[str]:
    """五段视图的排版；判定只来自 stage_state()，别在这里再算一遍。"""
    row, live = st["row"], st["live"]
    bits = [f"{'生成中' if live else '上一次'} #{st['ordinal']}", st["cohort"]]
    if row.get("runtimeGeneration") is not None:
        bits.append(f"run{row['runtimeGeneration']}")
    if not live and row.get("terminalReason"):
        bits.append(str(row["terminalReason"]))
    out = [" · ".join(bits) + f"   已用 {dur(st['total'])}" + ("" if live else "  ✓ 已交付")]
    for k in SEG_KEYS:
        sg, (p50, p90, mx) = st["segs"][k], st["exp"][k]
        if sg["state"] == "done":
            bar, tail = seg_bar(sg["el"], p50), f"✓ {dur(sg['el'])}"
        elif sg["state"] == "cur":
            bar, tail = seg_bar(sg["el"], p50), f"▸ {dur(sg['el'])}"
        elif sg["state"] == "na":
            bar, tail = "─" * SEG_BAR, "复用已在跑的 runtime"
        elif sg["state"] == "hole":
            bar, tail = "░" * SEG_BAR, "边界未知（并入下一段）"
        else:
            bar, tail = "░" * SEG_BAR, "等待"
        if k == "s3":
            exp = (f"同类 p50 {dur(p50)} · p90 {dur(p90)} (n={st['stats'].get('n')})"
                   if st["stats"] else "同类样本不足")
        else:
            exp = f"预算 p50 {dur(p50)} / max {dur(mx)}"
        out.append(cut(f"{SEG_NAME[k]}  {bar}  {pad(cut(tail, SEG_TAIL, ellipsis=False), SEG_TAIL)}{exp}", w))
    # ③ 段（占全程 95%）单独给一行活性证据：这一段里事件本来就少，光看时长判断不了责任方
    d = (st["prog"] or {}).get("data") or {}
    nd = ((st["node"] or {}).get("data") or {}).get("node")
    qr = ((st["stat"] or {}).get("data") or {}).get("queue_remaining")
    ev = []
    if d:
        ev.append(f"采样 {d.get('value')}/{d.get('max')}")
    if nd is not None:
        ev.append(f"节点 {nd or '收尾'}")
    if qr is not None:
        ev.append(f"远端排队 {qr}")
    if st["live"] and st["polls_rate"] is not None:
        ev.append(f"history 轮询 {st['polls_rate']:.1f}/s")
    opened = [e for e in st["probe"] if e.get("msg") == "ws.probe_open"]
    closed = [e for e in st["probe"] if e.get("msg") == "ws.probe_closed"]
    if opened and not closed:
        ev.append(f"远端探针在线（{len(opened)} 条）")
    elif closed:
        cd = closed[-1].get("data") or {}
        ev.append(f"远端探针 {cd.get('frames', 0)} 帧/{cd.get('secs', 0)}s（{cd.get('why')}）")
    if ev:
        out.append(cut("   " + " · ".join(ev), w))
    out.append(cut(f"判断  {MARK[st['level']]} {st['why'] or '—'}", w))
    seq = [f"{st['segs'][k]['msg']} t+{dur(st['segs'][k]['at'] - st['t0'])}" for k in SEG_KEYS
           if st["segs"][k]["state"] == "done" and st["segs"][k].get("msg")]
    if row.get("progress") is not None and row.get("progressAtMs") and row.get("createdAtMs"):
        frozen = ((row.get("deliveredAtMs") or st["now"] * 1000) - row["progressAtMs"]) / 1000.0
        if frozen > 30:
            seq.append(f"台账 progress {row['progress']}% 已冻结 {ago(frozen)}"
                       "（LibTV 的 /ws 十几秒就关，别拿它当进度）")
    if seq:
        out.append(cut("依据  " + " → ".join(seq), w))
    if detail:
        hb = (st["hb"] or {}).get("data") or {}
        if hb:
            # 远端计数只有新版 shim 才会带；旧 attempt 别画一串 None 骗人
            rem = ("" if not hb.get("remote_at") else
                   f" remote={hb.get('remote_value')}/{hb.get('remote_max')}"
                   f" node={hb.get('remote_node')} qr={hb.get('queue_remaining')}")
            out.append(cut(f"心跳  requests={hb.get('requests')} history_polls={hb.get('history_polls')}"
                           f" backfilled={hb.get('backfilled')} upstream_errors={hb.get('upstream_errors')}"
                           f"{rem}", w))
        if st["fails"]:
            out.append(cut("失败码  " + ", ".join(
                f"{e.get('msg')}@t+{dur((e.get('_t') or 0) - st['t0'])}" for e in st["fails"][:5]), w))
    return out


def stage_json(st: dict | None) -> dict | None:
    """snapshot --json 用的可序列化子集：判定与 TUI 同源，不带原始事件对象。"""
    if not st:
        return None
    out = {k: st[k] for k in ("ordinal", "attemptId", "phase", "cohort", "stats", "live",
                              "cur", "key", "why", "level", "total", "row", "segs", "exp",
                              "hb_age", "polls_rate", "na")}
    for k in ("prog", "node", "stat"):
        out[k] = (st.get(k) or {}).get("data")
    out["fails"] = [{"msg": e.get("msg"), "src": e.get("src"), "lvl": e.get("lvl"),
                     "at": round((e.get("_t") or 0) - st["t0"], 1), "data": e.get("data")}
                    for e in st["fails"]]
    out["probe"] = [{"msg": e.get("msg"), "at": round((e.get("_t") or 0) - st["t0"], 1),
                     "data": e.get("data")} for e in st["probe"]]
    return out


# ---- Design 四段视图：第三条线「这次生成为什么还没完」 ----------------------
# 为什么不能照抄五段：Design 没有 attempt 台账（起点只能从事件流现推）、没有托管启动段
# （反代常驻，不 spawn、不签名握手）、也没有交付信号（④ 的终点只能是「最后一个 /view」）。
# 所以四段 = ① 会话素材 → ② 提交 → ③ 远端执行 → ④ 产物回传，边界全从 design_proxy 已有的
# http.request / upstream.error / ws.* 事件推，不改运行体。条形口径与 stage_lines 同一套字。
DSEG_KEYS = ("d1", "d2", "d3", "d4")
DSEG_NAME = {"d1": "① 会话素材", "d2": "② 会话提交", "d3": "③ 远端执行", "d4": "④ 产物回传"}
# 内置经验预算 (p50, max) 秒：Design 侧没有历史台账 → 给不了同类 p50/p90（原型标 [账] 那一档）。
# ③ 借同集群 LibTV cohort 的实测跨度（同一批 4090、同一份 graph 形状），屏上要标「内置经验」。
DESIGN_BUDGET = {"d1": (2.0, 9.0), "d2": (1.0, 4.0), "d3": (157.0, 302.0), "d4": (3.0, 12.0)}
# gateway 的 ② 还包含等待内嵌 ComfyUI 前端初始化与工作流编译；成功样本约 10-16 s，
# 60 s 是上游自己报出来的初始化超时。不能拿纯 HTTP POST 的 1/4 s 预算误判正常冷启动。
DESIGN_GATEWAY_BUDGET = (12.0, 60.0)
# 会话起点：从「提交」往回看同一台上最近一条明显属于这次生成的请求；
# 静态资源与状态口是前端在浏览，拿来当起点会把「打开页面到点生成」算进 ①。
DSEG_ANCHOR_PATHS = ("/upload/image", "/upload/", "/prompt", "/object_info", "/history")
DSEG_START_GAP = 120.0
DSEG_LIVE = 180.0        # 最后一个 /view 之后还可能有第二路产物；超过就判「这次结束」
DSEG_QUEUE = 30.0        # ③ 短于此值时说「多半在排队」而不是「在出图」：没有帧，只能按量级分
DSEG_FAIL_MSGS = ("upstream.error", "ws.connect_failed")


def dpath(e: dict) -> str:
    """事件里的 path 可能带 Design 前端的 /api 前缀，归一到 ComfyUI 自己的路由名。"""
    p = str(((e.get("data") or {}).get("path")) or "").split("?")[0]
    if p == "/api":
        return "/"
    return p[4:] if p.startswith("/api/") else p


def dups(e: dict) -> str:
    """事件里的 upstream。ws.* 带的是反代自己的 base（选路发生在 HTTP 侧），
    所以这个值只对 http.request 有意义。"""
    return str((e.get("data") or {}).get("upstream") or "")


def dreq(e: dict, method: str, prefix: str, ok: bool = True) -> bool:
    """一条 http.request 是否 = 某 method + 某路径前缀（ok=True 只要 2xx/3xx）。"""
    if e.get("msg") != "http.request":
        return False
    d = e.get("data") or {}
    if str(d.get("method", "")).upper() != method:
        return False
    if not dpath(e).startswith(prefix):
        return False
    try:
        st = int(d.get("status") or 0)
    except (TypeError, ValueError):
        return not ok
    return (200 <= st < 400) if ok else (st >= 400)


def _design_index(evs: list[dict]) -> dict:
    """一次遍历给 Design 事件建索引：每条事件只算一次路径/状态/归属，任务摘要循环不再反复扫全量。"""
    idx: dict = {
        "all": [], "by_up": {}, "prompt_ok_all": [], "prompt_bad_all": [],
        "ws_open": [], "ws_closed": [], "ps": [], "ps_by_pid": {},
        "finish": [], "finish_by_pid": {}, "remote": [], "fail_pool": [],
    }

    def bucket(up: str) -> dict:
        b = idx["by_up"].get(up)
        if b is None:
            b = idx["by_up"][up] = {
                "all": [], "prompt_ok": [], "prompt_bad": [], "upload_ok": [], "upload_bad": [],
                "obj": [], "hist": [], "view": [], "post_prompt_exact": [],
                "media_ok": [], "media_bad": [],
            }
        return b

    for e in evs:
        d = e.get("data") or {}
        t = e.get("_t") or 0.0
        up = str(d.get("upstream") or "")
        msg = e.get("msg")
        meth = str(d.get("method") or "")
        path = dpath(e)
        try:
            st = int(d.get("status") or 0)
            parsed_st = True
        except (TypeError, ValueError):
            st, parsed_st = 0, False
        fpid = str(d.get("prompt_id") or d.get("promptId") or "")
        hpid = None
        if msg == "http.request" and meth.upper() == "GET" and path.startswith("/history"):
            m = re.search(r"/history/([^/?]+)", path)
            if m:
                hpid = urllib.parse.unquote(m.group(1))
        rec = (e, t, up, msg, meth, path, st, parsed_st, fpid, hpid)
        idx["all"].append(rec)
        if up:
            bucket(up)["all"].append(rec)
        is_http = msg == "http.request"
        is_pb = is_ub = False
        if is_http:
            mu = meth.upper()
            ok_st = parsed_st and 200 <= st < 400
            bad_st = (not parsed_st) or st >= 400
            if mu == "POST" and path.startswith("/prompt"):
                if ok_st:
                    b = bucket(up)
                    b["prompt_ok"].append(rec)
                    idx["prompt_ok_all"].append(rec)
                elif bad_st:
                    b = bucket(up)
                    b["prompt_bad"].append(rec)
                    idx["prompt_bad_all"].append(rec)
                    is_pb = True
            if mu == "POST" and path.startswith("/upload/image"):
                b = bucket(up)
                if ok_st:
                    b["upload_ok"].append(rec)
                elif bad_st:
                    b["upload_bad"].append(rec)
                    is_ub = True
            if mu == "GET" and ok_st:
                if path.startswith("/object_info"):
                    bucket(up)["obj"].append(rec)
                if path.startswith("/history"):
                    bucket(up)["hist"].append(rec)
                if path.startswith("/view"):
                    bucket(up)["view"].append(rec)
        if msg == "prompt.media":
            # H3/Design 的参考素材是反代自己 PUT 上去的，客户端侧没有 /upload 可对；
            # 这条事件带 ms 与 sig，是 ① 唯一可归属的口径。
            bucket(up)["media_ok"].append(rec)
        elif msg == "prompt.media.failed":
            bucket(up)["media_bad"].append(rec)
        if meth == "POST" and path == "/prompt":
            # 旧口径 prompt_times 不要求 msg==""（原实现只看 data.method 与 dpath）
            bucket(up)["post_prompt_exact"].append(rec)
        if msg == "ws.open":
            idx["ws_open"].append(rec)
        elif msg == "ws.closed":
            idx["ws_closed"].append(rec)
        elif msg == "prompt.submitted":
            idx["ps"].append(rec)
            if fpid and fpid not in idx["ps_by_pid"]:
                idx["ps_by_pid"][fpid] = rec
        elif msg == "generation.finish":
            idx["finish"].append(rec)
            if fpid:
                idx["finish_by_pid"][fpid] = rec      # 后者覆盖前者 = 旧实现的 reversed() 取末条
        elif str(msg or "").startswith("remote."):
            idx["remote"].append(rec)
        if (msg in DSEG_FAIL_MSGS or msg == "remote.error"
                or (msg == "generation.finish" and d.get("phase") == "error")
                or is_pb or is_ub):
            idx["fail_pool"].append(rec)
    return idx


_EMPTY_DESIGN_BUCKET: dict = {
    "all": [], "prompt_ok": [], "prompt_bad": [], "upload_ok": [], "upload_bad": [],
    "obj": [], "hist": [], "view": [], "post_prompt_exact": [],
    "media_ok": [], "media_bad": [],
}


def _chain_start(cands: list[dict], from_t: float) -> float | None:
    """会话起点：从 from_t 往回沿锚点请求串链，间隔超过 DSEG_START_GAP 就断，取链首。

    只用 /upload* 与 /object_info 串链：静态资源和状态口是前端在浏览，把整段浏览算进 ①
    会让「打开页面到点生成」变成 47 秒素材；上一轮生成的 /history 轮询同理会串错会话。
    """
    t, start = from_t, None
    for e in sorted(cands, key=lambda x: -(x.get("_t") or 0.0)):
        et = e.get("_t") or 0.0
        if et > t:
            continue
        if t - et > DSEG_START_GAP:
            break
        start, t = et, et
    return start


def design_attempt(evs: list[dict], now: float, prompt: dict | None = None,
                   gw: dict | None = None, views_ambiguous: bool = False,
                   next_prompt_at: float | None = None,
                   _idx: dict | None = None) -> dict | None:
    """指定这次生成的段边界；未给 prompt 时保持旧的「最近一次」语义。

    只有素材没有提交（Design 卡在传图 / 上游 413）也算「有一次」：那时 ① 就是进行中段，
    四段照样有主角 —— 这正是原型里最该被看见的那一屏。

    _idx 是 _design_index(evs) 的预索引；给了就只扫本任务所属 upstream 的分桶，
    不再对全量事件反复做 dreq/dpath（TUI 每帧要算全部历史任务）。
    """
    idx = _idx if _idx is not None else _design_index(evs)
    ups_of = lambda e: str((e.get("data") or {}).get("upstream") or "")

    def rec_e(r) -> dict:
        return r[0]

    if prompt is None:
        pe0 = rec_e(idx["prompt_ok_all"][-1]) if idx["prompt_ok_all"] else None
        pb0 = rec_e(idx["prompt_bad_all"][-1]) if idx["prompt_bad_all"] else None
        prompt = max((e for e in (pe0, pb0) if e is not None), key=lambda e: e.get("_t") or 0.0,
                     default=None)
    pe = prompt if prompt is not None and dreq(prompt, "POST", "/prompt") else None
    pb = prompt if prompt is not None and dreq(prompt, "POST", "/prompt", ok=False) else None
    at = prompt.get("_t") or 0.0 if prompt else 0.0
    ups = ups_of(prompt) if prompt else ""
    if prompt is None:
        for r in reversed(idx["all"]):
            up_r, path_r = r[2], r[5]
            if up_r and path_r not in ("/system_stats", "/features"):
                ups = up_r
                break
    b = idx["by_up"].get(ups, _EMPTY_DESIGN_BUCKET)
    if prompt is None and ups:
        at = max((r[1] for r in idx["all"] if r[2] == ups), default=0.0)
    prompt_times = [r[1] for r in b["post_prompt_exact"]
                    if r[0] is not prompt]
    previous_prompt_at = max((t for t in prompt_times if t < at), default=0.0) if prompt else 0.0

    def upload_mine(r) -> bool:
        t = r[1]
        return previous_prompt_at < t <= at if prompt else True

    uploads = [r[0] for r in b["upload_ok"] if upload_mine(r)]
    bad_uploads = [r[0] for r in b["upload_bad"] if upload_mine(r)]
    if not uploads and not bad_uploads and prompt is None:
        return None
    # 上传失败后 Design 会重试：① 的终点取「最后一次尝试」，成功或失败都算把这段停在哪儿说清楚
    upload_end = max((e.get("_t") or 0.0 for e in uploads + bad_uploads), default=None)
    # H3/Design 的参考素材是反代自己 PUT 到实例的，客户端侧没有 /upload 可对；那条
    # prompt.media 带 ms（整段暂存耗时）与 sig（与那次 /prompt 同源），是 ① 唯一可归属口径。
    psig = str(((prompt or {}).get("data") or {}).get("sig") or "")

    def media_mine(r) -> bool:
        if r[1] <= previous_prompt_at or (prompt is not None and r[1] > at):
            return False
        msig = str(((r[0]).get("data") or {}).get("sig") or "")
        return not msig or not psig or msig == psig

    media_ok = [r[0] for r in b["media_ok"] if media_mine(r)]
    media_bad = [r[0] for r in b["media_bad"] if media_mine(r)]
    media_end = max((e.get("_t") or 0.0 for e in media_ok + media_bad), default=None)
    # ms 是反代自己量的暂存秒数，不是两个事件相减，因此可以照实显示（④ 的 durationMs 同理）
    media_ms = sum(float(((e.get("data") or {}).get("ms") or 0.0)) for e in media_ok)
    after = at if prompt else (upload_end or at)
    anchors = uploads + bad_uploads + [
        r[0] for r in b["obj"] if r[1] > previous_prompt_at]
    t0 = _chain_start(anchors, upload_end or at)
    if t0 is None:
        ws = [r[0] for r in idx["ws_open"] if r[1] <= at and at - r[1] <= DSEG_START_GAP]
        t0 = max((e.get("_t") or 0.0 for e in ws), default=None)
    # [帧]/[账] 之后才有的字段：prompt_id（把远端帧归到这次）、工作流签名（找同类台账）、
    # 收线帧（executing:{node:null} 落在台账里 = 远端真算完了，不必再拿首个 /view 当替身）
    pd = str(((prompt or {}).get("data") or {}).get("prompt_id") or "")
    if not pd:
        sub = next((r[0] for r in reversed(idx["ps"]) if abs(r[1] - at) <= 5.0), None)
        pd = str(((sub or {}).get("data") or {}).get("prompt_id") or "")
    if not pd and gw:
        pd = str(gw.get("provider_task_id") or "")

    def history_mine(r) -> bool:
        if r[9] is not None:
            return bool(pd) and r[9] == pd
        # 裸 /history 是聚合响应；同实例并发且无法区分内容时，不算当前任务的边界。
        # 即使两次提交没有重叠，较早任务也不能把下一次提交后的轮询算到自己头上。
        return not (views_ambiguous
                    or (next_prompt_at is not None and r[1] >= next_prompt_at))

    hist_events = [r[0] for r in b["hist"] if r[1] > after and history_mine(r)]
    hist = hist_events[0] if hist_events else None

    def view_mine(r) -> bool:
        fpid = r[8]
        if fpid:
            return fpid == pd
        # 旧 proxy 的 /view 没有 prompt_id；同实例并发时宁可 unknown，也不猜产物归属。
        return not (views_ambiguous
                    or (next_prompt_at is not None and r[1] >= next_prompt_at))

    views = [r[0] for r in b["view"] if r[1] > after and view_mine(r)]
    sig = (str(((prompt or {}).get("data") or {}).get("sig") or "")
           or str((((idx["ps_by_pid"].get(pd) or (None,))[0] or {}).get("data") or {})
                  .get("sig") or ""))
    fin = idx["finish_by_pid"].get(pd)[0] if pd and pd in idx["finish_by_pid"] else None
    fd = (fin or {}).get("data") or {}
    computed_at = None if fin else ((gw or {}).get("computed_at") if gw else None)
    return {"prompt": prompt, "prompt_at": (at if prompt else None), "t0": t0, "after": after,
            "prompt_ok": pe is not None and (pb is None or (pe.get("_t") or 0) >= (pb.get("_t") or 0)),
            "upstream": ups or None, "upload_end": upload_end,
            "media_end": media_end, "media_ms": (media_ms or None),
            "media_events": len(media_ok) + len(media_bad),
            "bad_media_events": media_bad,
            "uploads": len(uploads), "bad_uploads": len(bad_uploads),
            "bad_upload_events": bad_uploads,
            "hist": hist, "hist_at": (hist or {}).get("_t"), "hist_events": hist_events,
            "polls": len(hist_events), "views_ambiguous": views_ambiguous,
            "views": len(views), "view_first": (views[0].get("_t") if views else None),
            # /view 的 durationMs = 反代把上游响应写完那几秒，是 ④ 唯一真口径；
            # 时间戳差只是「两路产物相隔多久」
            "view_ms": sum(float((e.get("data") or {}).get("durationMs") or 0.0) for e in views),
            "view_at": (views[-1].get("_t") if views else None),
            "prompt_id": pd or None, "sig": sig or None,
            "done_at": (fin.get("_t") if fin else computed_at),
            "done_phase": fd.get("phase") if fin else ("computed" if computed_at else None),
            "done_source": "finish" if fin else ("gateway.status" if computed_at else None),
            "remote_s": (float(fd["remote_s"]) if isinstance(fd.get("remote_s"), (int, float))
                         else None),
            "samples": fd.get("samples"), "rnode": fd.get("node")}


def _design_gateway_record(evs: list[dict], begin: dict) -> dict:
    """一次 provider.submit.begin 的独立归属；并发重试不能共用最后一个 task 状态。"""
    bd = begin.get("data") or {}
    task = str(bd.get("task_id") or "")
    sid = str(bd.get("submission_id") or task)
    related = []
    for e in evs:
        if e.get("msg") == "gateway.provider.status":
            continue                            # 等 provider_task_id 确定后单独按 pid 接
        if (e.get("_t") or 0) < (begin.get("_t") or 0):
            continue
        d = e.get("data") or {}
        if str(d.get("task_id") or "") != task:
            continue
        esid = str(d.get("submission_id") or "")
        if esid and esid != sid:
            continue
        related.append(e)
    submit = next((e for e in related if e.get("msg") == "gateway.comfy.submit.begin"), None)
    compile_begin = next((e for e in related if e.get("msg") == "gateway.comfy.compile.begin"), None)
    failed = next((e for e in reversed(related) if e.get("msg") == "gateway.comfy.failed"), None)
    submit_end = next((e for e in reversed(related)
                       if e.get("msg") == "gateway.provider.submit.end"), None)
    end = (submit_end if submit_end is not None
           and (submit_end.get("data") or {}).get("outcome") in ("rejected", "failed", "error")
           else None)
    task_fail = next((e for e in reversed(related) if e.get("msg") == "gateway.task.failed"), None)
    provider_pid = str(((submit_end or {}).get("data") or {}).get("provider_task_id") or "")
    statuses = []
    if provider_pid:
        statuses = [e for e in evs if e.get("msg") == "gateway.provider.status"
                    and (e.get("_t") or 0) >= (begin.get("_t") or 0)
                    and str((e.get("data") or {}).get("task_id") or "") == task
                    and str((e.get("data") or {}).get("provider_task_id") or "") == provider_pid]
        related = sorted(related + statuses, key=lambda e: e.get("_t") or 0)
    status_event = statuses[-1] if statuses else None
    sd = (status_event or {}).get("data") or {}
    status = str(sd.get("outcome") or "")
    terminal = task_fail or failed or end
    ends = [e for e in (failed, end, task_fail) if e is not None]
    end_at = max((e.get("_t") or 0 for e in ends), default=None)
    fd = (failed or end or task_fail or {}).get("data") or {}
    td = (task_fail or {}).get("data") or {}
    return {"task_id": task, "submission_id": sid, "provider_task_id": provider_pid or None,
            "capability": bd.get("capability_id"), "begin_at": begin.get("_t"),
            "compile_at": (compile_begin or {}).get("_t"),
            "last_at": max((e.get("_t") or 0 for e in related), default=begin.get("_t")),
            "end_at": end_at,
            "reached_prompt": submit is not None or (submit_end is not None and end is None),
            "failed_event": terminal,
            "status_event": status_event, "status": status or None,
            "status_at": (status_event or {}).get("_t"),
            "computed_at": ((status_event or {}).get("_t") if status == "computed" else None),
            "status_failed": status == "failed",
            "phase": fd.get("phase"), "code": fd.get("code") or td.get("code") or sd.get("code"),
            "message": td.get("message"), "elapsed_ms": fd.get("elapsed_ms")}


def design_gateway_attempts(evs: list[dict]) -> list[dict]:
    begins = [e for e in evs if e.get("msg") == "gateway.provider.submit.begin"]
    return [_design_gateway_record(evs, begin) for begin in begins]


def design_gateway_attempt(evs: list[dict]) -> dict | None:
    rows = design_gateway_attempts(evs)
    return rows[-1] if rows else None


def design_health(d: dict, checks: list[dict]) -> tuple[str, str, str]:
    """反代归属退成一行：bind_failed / managedBy 不是我方时四段全是灰，
    那种时候要说的是「先修反代」，不是「这次生成卡在哪段」。判据仍来自 doctor/status。"""
    bind = next((c for c in checks if c["name"].startswith("Design 反代")
                 and c["level"] in (WARN, ERR)), None)
    if bind:
        return (ERR, "反代不健康", str(bind.get("detail") or bind.get("hint") or ""))
    if d.get("responding"):
        lvl = OK if d.get("managed") else WARN
        own = "我方反代" if d.get("managed") else "18188 上不是我方进程（真实后端？）"
        return (lvl, own, f"pid {','.join(map(str, d.get('pids') or [])) or '—'}")
    return (INFO, "18188 没在跑（ctl design-up 起，独立产品线）", "")


def design_gateway_stage_state(gw: dict, health: str, health_lvl: str,
                               health_extra: str, now: float) -> dict:
    """gateway 已接单、但还没把 POST /prompt 交到 18188 时的 ② 状态。"""
    t0 = gw["begin_at"] or now
    end = gw.get("end_at")
    live = end is None
    el = max(0.0, (now if live else end) - t0)
    p50, mx = DESIGN_GATEWAY_BUDGET
    # gateway 说「已提交」但反代没有这次 /prompt：③ 的边界是「不知道」，不是「还没开始」
    tail = ("没有 POST /prompt" if not gw.get("reached_prompt")
            else "gateway 已 submit，但 18188 没有这次 POST /prompt 的记录（失败在素材暂存/转发之前）")
    if end is not None:
        phase = gw.get("phase") or "submit"
        where = "前端编译" if phase == "compile.begin" else f"gateway {phase}"
        detail = gw.get("message") or gw.get("code") or "见 gateway 日志"
        why = f"② {where}失败：{detail}；{tail}"
        level = ERR
    else:
        why = (f"② gateway 已 submit，但 18188 还没这次 POST /prompt · 已 {dur(el)}"
               if gw.get("reached_prompt")
               else f"② 正在初始化/编译内嵌 ComfyUI，尚未 POST /prompt · 已 {dur(el)}")
        level = OK
        if el > mx:
            why += f"；超过 {ago(mx)}，可能撞上前端初始化超时"
            level = ERR
        elif el > p50:
            why += f"；已过常见编译耗时 {ago(p50)}，先等 gateway 的 60 s 超时结论"
            level = WARN
    att = {"prompt": None, "prompt_at": None, "t0": t0, "after": t0, "prompt_ok": False,
           "upstream": None, "upload_end": None, "uploads": 0, "bad_uploads": 0,
           "hist": None, "hist_at": None, "views": 0, "view_first": None, "view_ms": 0.0,
           "view_at": None, "prompt_id": None, "sig": None, "done_at": None,
           "done_phase": None, "remote_s": None, "samples": None, "rnode": None}
    segs = {"d1": {"state": "hole", "el": None},
            "d2": {"state": "cur" if live else "fail", "el": el, "at": end},
            "d3": {"state": "wait" if not gw.get("reached_prompt") else "hole", "el": None},
            "d4": {"state": "wait", "el": None}}
    summary = {k: gw.get(k) for k in ("task_id", "submission_id", "capability", "begin_at",
                                      "compile_at", "end_at", "phase", "code", "message",
                                      "reached_prompt")}
    return {"ts": now, "health": health, "health_level": health_lvl, "health_extra": health_extra,
            "unreachable": False, "att": att, "prompt": None, "up": None,
            "t0": t0, "at": None, "live": live, "total": el, "segs": segs,
            "exp": {**DESIGN_BUDGET, "d2": DESIGN_GATEWAY_BUDGET},
            "budget_source": "builtin", "cohort_n": 0, "cohort_min": None, "cohort_max": None,
            "frames": 0, "rsamp": None, "rnode": "", "rqr": None, "rerr": None,
            "done_at": None, "cur": "d2", "key": "d2", "why": why, "level": level,
            "fails": ([gw["failed_event"]] if gw.get("failed_event") else []),
            "views": 0, "view_at": None, "view_age": None, "hist_age": None,
            "polls": 0, "polls_rate": None, "closed": None, "gateway": summary}


def design_task_entries(evs: list[dict], gw_evs: list[dict]) -> list[dict]:
    """把 gateway task 与 proxy /prompt 合成独立任务，新的在前。"""
    gws = design_gateway_attempts(gw_evs)
    by_pid = {str(g.get("provider_task_id") or ""): g for g in gws if g.get("provider_task_id")}
    prompts = [e for e in evs if (dreq(e, "POST", "/prompt")
                                  or dreq(e, "POST", "/prompt", ok=False))]
    entries: list[dict] = []
    used_gw: set[int] = set()
    for p in prompts:
        pid = str((p.get("data") or {}).get("prompt_id") or "")
        gw = by_pid.get(pid)
        if gw is not None:
            used_gw.add(id(gw))
        t = p.get("_t") or 0.0
        entries.append({"key": pid or f"prompt:{t:.6f}:{ups_of_event(p)}",
                        "prompt": p, "prompt_id": pid or None, "gw": gw,
                        "begin_at": (gw or {}).get("begin_at") or t, "prompt_at": t,
                        "upstream": ups_of_event(p)})
    for gw in gws:
        if id(gw) in used_gw or (gw.get("provider_task_id") and
                                 any(e["prompt_id"] == gw["provider_task_id"] for e in entries)):
            continue
        entries.append({"key": f"gw:{gw['submission_id']}", "prompt": None,
                        "prompt_id": gw.get("provider_task_id"), "gw": gw,
                        "begin_at": gw.get("begin_at"), "prompt_at": None,
                        "upstream": None})
    entries.sort(key=lambda e: e.get("prompt_at") or e.get("begin_at") or 0.0, reverse=True)
    for e in entries:
        e["next_prompt_at"] = None
        if e.get("prompt") and e.get("upstream"):
            later = [o["prompt_at"] for o in entries
                     if o is not e and o.get("prompt") and o.get("upstream") == e["upstream"]
                     and (o.get("prompt_at") or 0.0) > (e.get("prompt_at") or 0.0)]
            e["next_prompt_at"] = min(later) if later else None
    for e in entries:
        e["views_ambiguous"] = False
        if not e.get("prompt") or not e.get("upstream"):
            continue
        start = e["prompt_at"] or e["begin_at"] or 0.0
        g = e.get("gw") or {}
        end = g.get("status_at") if g.get("status") in ("computed", "failed") else None
        for o in entries:
            if o is e or not o.get("prompt") or o.get("upstream") != e["upstream"]:
                continue
            os_ = o.get("prompt_at") or o.get("begin_at") or 0.0
            og = o.get("gw") or {}
            oe = og.get("status_at") if og.get("status") in ("computed", "failed") else None
            if end is not None and oe is not None:
                overlap = start < oe and os_ < end
            else:
                overlap = abs(start - os_) <= DSEG_LIVE
            if overlap:
                e["views_ambiguous"] = True
                break
    return entries


def ups_of_event(e: dict) -> str:
    return str((e.get("data") or {}).get("upstream") or "")


_AUTO_ENTRY = object()


def design_stage_state(s: dict, _entry=_AUTO_ENTRY, _idx: dict | None = None) -> dict | None:
    """当前选中任务的四段状态；默认最新，s['design_select'] 可用完整 id/前缀切换。

    _idx 由自动入口建一次后传给每个任务，避免每帧对全量事件重复建索引。
    """
    if _entry is _AUTO_ENTRY:
        evs = [e for e in (s.get("design_evs") or []) if e.get("src") == "design"]
        idx = _design_index(evs)
        entries = design_task_entries(evs, s.get("design_gw_evs") or [])
        if not entries:
            return design_stage_state(s, _entry=None, _idx=idx)
        wanted = str(s.get("design_select") or "").strip()
        chosen = entries[0]
        if wanted:
            chosen = next((e for e in entries if e["key"] == wanted
                           or str(e.get("prompt_id") or "") == wanted
                           or str((e.get("gw") or {}).get("task_id") or "") == wanted
                           or e["key"].startswith(wanted)
                           or str(e.get("prompt_id") or "").startswith(wanted)
                           or str((e.get("gw") or {}).get("task_id") or "").startswith(wanted)),
                          entries[0])
        st = design_stage_state(s, _entry=chosen, _idx=idx)
        tasks = []
        for e in entries:
            x = st if e is chosen else design_stage_state(s, _entry=e, _idx=idx)
            g = e.get("gw") or {}
            tasks.append({"key": e["key"], "task_id": g.get("task_id"),
                          "prompt_id": e.get("prompt_id"), "selected": e is chosen,
                          "level": x.get("level"), "cur": x.get("cur"),
                          "why": x.get("why"), "live": x.get("live"),
                          "total": x.get("total"), "status": g.get("status"),
                          "begin_at": e.get("prompt_at") or e.get("begin_at")})
        if st is not None:
            st["tasks"] = tasks
            st["task_key"] = chosen["key"]
        return st
    now = s["ts"]
    d = (s.get("status") or {}).get("design") or {}
    lvl, health, extra_h = design_health(d, s.get("checks") or [])
    if d.get("responding"):
        rt = d.get("routes") or {}
        extra_h = " · ".join(x for x in (
            extra_h,
            f"backend {d.get('version') or '—'}" + (f"/{d.get('buildId')}" if d.get("buildId") else ""),
            f"亲和 clients={rt.get('clients', 0)} prompts={rt.get('prompts', 0)}"
            f" files={rt.get('files', 0)} names={rt.get('names', 0)}",
            "路由 " + (time.strftime("%H:%M:%S", time.localtime(rt["savedAt"] / 1000))
                       if rt.get("exists") and rt.get("savedAt") else "未持久化")) if x)
    if not d.get("responding"):
        # 反代不在或归属不对：四段没有证据来源，别画一排 0 秒假装在看这次生成
        return {"health": health, "health_level": lvl, "health_extra": extra_h,
                "unreachable": True, "live": False, "level": lvl if lvl != OK else ERR,
                "why": f"先修反代，再看四段 —— {health}", "segs": {}, "exp": {},
                "at": None, "total": None, "up": None, "fails": [], "views": 0,
                "view_age": None, "polls": 0, "polls_rate": None, "att": None,
                "hist_age": None, "closed": None, "cur": None, "key": None}
    evs = [e for e in (s.get("design_evs") or []) if e.get("src") == "design"]
    idx = _idx if _idx is not None else _design_index(evs)
    entry = _entry if isinstance(_entry, dict) else None
    prompt = (entry or {}).get("prompt")
    gw = (entry or {}).get("gw")
    att = design_attempt(evs, now, prompt=prompt, gw=gw,
                        views_ambiguous=bool((entry or {}).get("views_ambiguous")),
                        next_prompt_at=(entry or {}).get("next_prompt_at"), _idx=idx)
    if gw and not prompt:
        # 只有 gateway 侧证据（这次没在 18188 留下 POST /prompt，素材暂存就失败时就是这样）：
        # 主角必须是这个 gateway 任务，绝不能回退成「窗口里最近一次 /prompt」——
        # 那是另一个任务的边界，会把两小时前的失败画成「正在跟的这次 · 已用 150m」。
        return design_gateway_stage_state(gw, health, lvl, extra_h, now)
    if att is None:
        return {"health": health, "health_level": lvl, "health_extra": extra_h,
                "unreachable": False, "live": False, "att": None, "at": None, "total": None,
                "up": None, "fails": [], "segs": {}, "exp": {},
                "views": 0, "view_age": None, "polls": 0, "polls_rate": None,
                "hist_age": None, "closed": None, "level": INFO, "prompt": None,
                "cur": None, "key": None,
                "why": "没有正在跟的这次 —— 窗口里既没有 POST /prompt，也没有 /upload/image"
                       "（Design 打开页面只产生 /system_stats、/features 与静态资源）"}
    t0 = att["t0"] if att["t0"] is not None else (att["prompt_at"] or att["after"])
    # 失败码只算选中任务：同卡并发时既不能收另一个 prompt 的 4xx，也不能收它的 remote.error。
    def fail_mine(e: dict) -> bool:
        t = e.get("_t") or 0.0
        if t < t0:
            return False
        d = e.get("data") or {}
        if e is not att["prompt"] and d.get("method") == "POST" and dpath(e) == "/prompt":
            return False
        if dreq(e, "POST", "/upload/image", ok=False):
            return e in att["bad_upload_events"]
        if d.get("upstream") and att["upstream"] and d.get("upstream") != att["upstream"]:
            return False
        fpid = str(d.get("prompt_id") or d.get("promptId") or "")
        if att["prompt_id"] and fpid and fpid != att["prompt_id"]:
            return False
        if not fpid and e is not att["prompt"]:
            next_prompt_at = (entry or {}).get("next_prompt_at")
            if next_prompt_at is not None and t >= next_prompt_at:
                return False
            # 既没有 prompt_id 也没有 upstream（代理自己判定的 /prompt 失败就是这样）：
            # 离这次提交已超过 DSEG_LIVE 就归不到这次，别把别人的失败挂到早已收线的旧任务上。
            if not d.get("upstream") and t - att["after"] > DSEG_LIVE:
                return False
            # GET /queue 是 gateway 的多实例聚合活性检查，不是生成链路的一环：
            # fanout 里某一台抖动超时就记一条无 upstream/prompt_id 的 upstream.error（01-02
            # 实测把走 8001 的成功生成染成 ERR）。它不属于任何一次提交，一律不归。
            if e.get("msg") == "upstream.error" and dpath(e) == "/queue":
                return False
            # 重叠期间的 upstream.error / 无 id /view 错误无法辨认属于哪一路；宁可不报，也不串任务。
            if (entry or {}).get("views_ambiguous") and t >= att["after"]:
                return False
        return (e.get("msg") in DSEG_FAIL_MSGS
                or e.get("msg") == "remote.error"
                or (e.get("msg") == "generation.finish" and d.get("phase") == "error")
                or dreq(e, "POST", "/prompt", ok=False)
                or dreq(e, "POST", "/upload/image", ok=False))

    fails = [r[0] for r in idx["fail_pool"] if fail_mine(r[0])]
    if gw and gw.get("status_failed") and gw.get("status_event"):
        fails.append(gw["status_event"])
    fails = sorted(fails, key=lambda e: e.get("_t") or 0)
    status_failed = bool((gw or {}).get("status_failed"))
    end = att["view_at"]                       # 只界定 ④；任务失败时间不能伪装成产物回传
    status_at = (gw or {}).get("status_at") if (gw or {}).get("status") in ("computed", "failed") else None
    # 这次提交以 4xx 收尾时，失败那一刻就是终点：没有产物 ≠ 还在跑，
    # 否则两小时前那次 400 会被一直显示成「正在跟的这次 · 已用 150m」。
    prompt_fail_at = att["prompt_at"] if (att["prompt"] and not att["prompt_ok"]) else None
    terminal_at = end or att["done_at"] or status_at or prompt_fail_at
    live = (not status_failed and terminal_at is not None and now - terminal_at <= DSEG_LIVE) \
        if terminal_at is not None else not status_failed
    total = (now if live or terminal_at is None else terminal_at) - t0
    # 没提交过 → ① 的边界不算完成（那次上传是这段正在做的事），主角就停在 ①
    # ③ 的终点优先用**收线帧**（远端推的 executing:{node:null}，反代旁路读进台账）；
    # 没有帧（旧日志 / 浏览器那条 WS 断了）才退回「第一个 /view」这个替身。
    # ④ 始终由 /view 界定：第一个 → 最后一个，跨度用 durationMs 求和。
    bounds = {"d1": ((att["upload_end"] or att.get("media_end")) if att["prompt"] else None),
              "d2": (att["prompt_at"] if att["prompt_ok"] else None),
              "d3": (att["done_at"] or att["view_first"]), "d4": end}
    segs: dict = {}
    prev, cur_key = t0, None
    for i, k in enumerate(DSEG_KEYS):
        b = bounds[k]
        # 只有一条上传、且它就是链首 → ① 的边界观察不到（与五段同一个 1 秒判定），
        # 画「边界未知」而不是「✓ 素材 ready · 0 秒」
        if k == "d1" and b is not None and b - prev < 1.0:
            segs[k] = {"state": "hole", "el": 0.0, "at": b}
        elif b is not None and b >= prev:
            segs[k] = {"state": "done", "el": max(0.0, b - prev), "at": b}
            prev = b
        elif att["t0"] is None and k == "d1":
            segs[k] = {"state": "hole", "el": None}
        elif any(bounds[kk] is not None and bounds[kk] >= prev for kk in DSEG_KEYS[i + 1:]):
            segs[k] = {"state": "hole", "el": None}
        elif cur_key is None:
            segs[k] = {"state": "cur", "el": max(0.0, (now if live else prev) - prev)}
            cur_key = k
        else:
            segs[k] = {"state": "wait", "el": None}
    if (att.get("media_ms") and att.get("upload_end") is None
            and bounds["d1"] is not None and segs["d1"]["state"] in ("hole", "done")):
        # ① 的这段秒数是反代自己量的（prompt.media.ms：HEAD + PUT 的整段暂存），不是两个事件
        # 相减，所以 6.3 s 这类短暂存也能照实画，不再退回「边界未知」。
        segs["d1"] = {"state": "done", "el": att["media_ms"] / 1000.0, "at": bounds["d1"]}
    if segs["d4"]["state"] == "done" and att["view_ms"]:
        # ④ 画的是「传了多少秒」，不是「第一路到最后一路隔了多久」——后者是 Design 隔多久去取
        # 下一块产物，不是回传耗时；相隔值另存 span 给判断行用
        segs["d4"]["span"] = (end or 0.0) - (att["view_first"] or end or 0.0)
        segs["d4"]["el"] = att["view_ms"] / 1000.0
    if att["views_ambiguous"] and not att["views"] and att["done_at"]:
        # 同实例并发 + 旧日志的 /view 无 prompt_id：③ 已有 gateway 结论，④ 只能标边界未知。
        segs["d4"] = {"state": "hole", "el": None}
        cur_key = "d4"
    if (att["prompt"] is not None and not att["prompt_ok"] and att["prompt_at"] is not None
            and segs["d2"]["state"] != "wait"):
        # 这次提交被上游 4xx 拒（missing_node_type、413、image too large…）：② 就是终点。
        # 以前它画成「进行中」，等于让一次已死的提交一直占着「正在跟的这次」。
        prev_b = bounds["d1"] if bounds["d1"] is not None else t0
        segs["d2"] = {"state": "fail",
                      "el": max(0.0, att["prompt_at"]
                                - (prev_b if prev_b is not None else att["prompt_at"])),
                      "at": att["prompt_at"]}
        for kk in ("d3", "d4"):
            if segs[kk]["state"] in ("cur", "hole"):
                segs[kk] = {"state": "wait", "el": None}
        cur_key = "d2"
    # history 轮询 = Design 前端每 ~1-2 s 打一次本地反代，它只证明「这次任务没被放弃」，
    # 不证明那台卡在算（与通路 1 同一条禁令：别把本地轮询当远端活性）。
    polls = att["hist_events"]
    polls_rate = None
    if len(polls) >= 2:
        dt = (polls[-1].get("_t") or 0) - (polls[0].get("_t") or 0)
        if dt > 0:
            polls_rate = (len(polls) - 1) / dt
    closed = [r[0] for r in idx["ws_closed"]
              if att["after"] <= r[1]
              and (att["hist_at"] is None or r[1] <= att["hist_at"])]
    # [帧]：反代在浏览器那条 WS 上顺路读的远端帧。三张 4090 是共用的 → 归属只认 prompt_id；
    # 没有 prompt_id（旧日志）时谈不上归属，别假装归到了这次。
    def _mine(e: dict) -> bool:
        if not att["prompt_id"]:
            return False                       # 没有 prompt_id（旧日志）→ 谈不上归属
        pid = str((e.get("data") or {}).get("prompt_id") or "")
        # 真 ComfyUI 的 status 帧不带 prompt_id：它是「这台卡前面排了几路」，
        # 不是某张图的进度 → 只在本任务自己的右边界内当队列快照用。
        t = e.get("_t") or 0.0
        next_prompt_at = (entry or {}).get("next_prompt_at")
        return pid == att["prompt_id"] or (
            not pid and e.get("msg") == "remote.status"
            and (next_prompt_at is None or t < next_prompt_at))

    frames = [r[0] for r in idx["remote"]
              if r[1] > att["after"] and _mine(r[0])]
    prog = [e for e in frames if e.get("msg") == "remote.progress"]
    pd_last = (prog[-1].get("data") or {}) if prog else {}
    rsamp = ((pd_last.get("value"), pd_last.get("max")) if prog else None)
    rnode = str(pd_last.get("node") or "") if prog else str(att.get("rnode") or "")
    rqr = next(((e.get("data") or {}).get("queue_remaining") for e in reversed(frames)
                if e.get("msg") == "remote.status"), None)
    rerr = next((e for e in frames if e.get("msg") == "remote.error"), None)
    # [账]：同一工作流签名（class_type + 模型名，不含提示词）的历史 remote_s = 同类分布
    same = sorted(float((r[0].get("data") or {}).get("remote_s")) for r in idx["finish"]
                  if (r[0].get("data") or {}).get("phase") == "executed"
                  and isinstance((r[0].get("data") or {}).get("remote_s"), (int, float))
                  and (not att["sig"] or (r[0].get("data") or {}).get("sig") == att["sig"]))
    cohort_n = len(same)
    key = cur_key or "d4"
    p50, mx = DESIGN_BUDGET[key]
    budget_source = "builtin"
    if key == "d3" and cohort_n >= 3:
        # 就近秩（nearest rank）：p50 取中间，p90 取 ceil(0.9n) —— 只有 3 条时 p90 就是最大值，
        # 别拿中位数冒充上界（那样「已过 p90」永远不会触发）
        p50, mx = same[cohort_n // 2], same[(9 * cohort_n + 9) // 10 - 1]
        budget_source = "cohort"
    blab = "同类实测" if budget_source == "cohort" else "内置经验"
    el = (segs[key].get("el") or 0.0) if segs[key]["state"] in ("cur", "done") else 0.0
    why, level = "", OK
    # 只有几条同类历史时 max 就是样本本身，越过它不构成 ERR（n<6 → 最多 WARN）
    over_max_is_err = not (budget_source == "cohort" and cohort_n < 6)
    if fails:
        f = fails[-1]
        if f.get("msg") == "gateway.provider.status" and att["prompt_at"]:
            fk = "d3"                          # provider 在远端执行后失败，不是 ④ /view 失败
        else:
            fk = next((k for k in DSEG_KEYS
                       if bounds[k] is not None and (f.get("_t") or 0) <= bounds[k]), key)
        bd = f.get("data") or {}
        if str(f.get("msg") or "").startswith("gateway."):
            desc = (f"gateway {bd.get('outcome') or bd.get('phase') or 'failed'}"
                    f"（{bd.get('code') or bd.get('error_code') or '见 gateway 日志'}）")
        elif f.get("msg") == "http.request":
            head = f"{bd.get('method')} {dpath(f)} {bd.get('status')}（{bd.get('upstream')}）"
            body = str(bd.get("responseBody") or "").replace("\n", " ")[:80]
            desc = f"{head}" + (f" → 上游回 {body}" if body else "")
        else:
            desc = f"{f.get('msg')} {dpath(f)}：{(bd.get('err') or '')[:80]}"
        if f.get("msg") in ("remote.error", "generation.finish"):
            desc = (f"远端报错 @ node {bd.get('node_id') or bd.get('node')}"
                    f"（{bd.get('node_type') or bd.get('err') or '?'}）："
                    + str(bd.get("message") or bd.get("exception_type") or "见事件流")[:80])
        why = f"{DSEG_NAME[fk]} 里 {desc}"
        level = ERR
    elif key == "d4" and segs["d4"]["state"] == "hole" and att["views_ambiguous"]:
        why = ("③ 已有完成结论，但同实例并发期间的旧 /view 没有 prompt_id；"
               "无法把产物唯一归属到这次，④ 保持边界未知")
        level = WARN
    elif key == "d3":
        if rerr is not None:
            rd = rerr.get("data") or {}
            why = (f"远端报错（{rd.get('node_type') or '?'} @ node {rd.get('node_id')}）："
                   + str(rd.get("message") or rd.get("exception_type") or "见事件流")[:90])
            level = ERR
        elif frames:
            wait = (f" · 前面还排着 {rqr} 路" if isinstance(rqr, int) and rqr > 0 else "")
            if isinstance(rqr, int) and rqr > 0 and el < DSEG_QUEUE:
                why = f"远端排队中（{wait.strip(' ·')}）→ ③ 才 {dur(el)}，别当成卡死"
                level = OK
            else:
                # 真 progress 帧不带节点名（探针那条尤其如此）→ 别画出「采样 7/20 @ 」这种半截话
                if rsamp:
                    step = f"采样 {rsamp[0]}/{rsamp[1]}" + (f" @ {rnode}" if rnode else "")
                else:
                    step = f"节点 {rnode}" if rnode else "只有队列/执行帧"
                why = f"远端在跑（{step}{wait}）→ ③ 已 {dur(el)}"
                level = ERR if el > mx and over_max_is_err else WARN if el > p50 else OK
        elif polls_rate and polls_rate > 0.2:
            why = (f"没有远端进度帧（浏览器那条 WS 上没读到，或它已经断），但 Design 还在轮询"
                   f" history（{polls_rate:.1f}/s）→ 任务没被放弃；" +
                   (f"③ 才 {dur(el)}，还没到出图量级 → 多半在排队" if el < DSEG_QUEUE
                    else f"③ 已 {dur(el)}，在出图量级，但没有帧 → 不知道算到哪一步"))
            level = WARN if el > mx else OK if el <= p50 else WARN
        elif polls:
            why = f"有 history 轮询但增速太低（{len(polls)} 次）→ 会话可能已经断了"
            level = WARN
        else:
            why = "无活性证据：既没有远端帧，也没有 history 轮询"
            level = ERR if el > mx and over_max_is_err else WARN
        if el > mx:
            why += f"；已超{blab} max {ago(mx)} → Design 不跨线共享签名亲和，先怀疑换了台 / 权重冷"
        elif el > p50:
            why += f"；已过{blab} p50 {ago(p50)} → 先怀疑换了台 / 权重冷加载，别只看队列"
    elif segs[key]["state"] == "cur":
        why = f"预算 p50 {ago(p50)} / max {ago(mx)}"
        level = WARN if el > p50 else OK
        if el > mx:
            why += " → 超出内置经验最大值"
            level = ERR
    elif key == "d4" and segs["d4"]["state"] == "done":
        xfer, span = segs["d4"]["el"], segs["d4"].get("span") or 0.0
        if live:
            why = (f"首块产物 t+{dur((att['view_first'] or 0) - att['after'])} 已回传，仍在轮询"
                   f" → 等后续产物（{att['views']} 块 · 传了 {dur(xfer)}"
                   + (f" · 两路相隔 {dur(span)}" if att["views"] > 1 else "") + "）")
        else:
            why = (f"产物已回传（/view ×{att['views']}，传了 {dur(xfer)}），最后一路 "
                   f"{ago(now - (end or now))} 前；入库与否只有 Design 侧知道（这里不写「已交付」）")
            if total > DESIGN_BUDGET["d3"][1] + sum(
                    mx for k, (_p, mx) in DESIGN_BUDGET.items() if k != "d3"):
                why += (f"；全程 {dur(total)} 偏长，大头在 {DSEG_NAME['d3']}"
                        "（没有同类分布，给不了 p50/p90）")
                level = WARN
    exp = {k: DESIGN_BUDGET[k] for k in DSEG_KEYS}
    if budget_source == "cohort":          # 只有主角是 ③ 时才换成同类实测，条形与判断同一口径
        exp["d3"] = (p50, mx)
    return {"ts": now, "health": health, "health_level": lvl, "health_extra": extra_h,
            "unreachable": False, "att": att, "prompt": att["prompt"], "up": att["upstream"],
            "t0": t0, "at": att["prompt_at"], "live": live, "total": total,
            "segs": segs, "exp": exp,
            "budget_source": budget_source, "cohort_n": cohort_n,
            "cohort_min": (same[0] if same else None),
            "cohort_max": (same[-1] if same else None),
            "frames": len(frames), "rsamp": rsamp, "rnode": rnode, "rqr": rqr,
            "rerr": rerr, "done_at": att["done_at"],
            "cur": cur_key, "key": key, "why": why, "level": level, "fails": fails,
            "task_id": (gw or {}).get("task_id"),
            "prompt_id": att["prompt_id"], "gateway_status": (gw or {}).get("status"),
            "views_ambiguous": att["views_ambiguous"],
            "views": att["views"], "view_at": end, "view_age": (now - end) if end else None,
            "hist_age": (now - att["hist_at"]) if att["hist_at"] else None,
            "polls": len(polls), "polls_rate": polls_rate, "closed": closed[-1] if closed else None}


def design_stage_lines(st: dict, w: int, detail: bool = False) -> list[str]:
    """Design 四段视图的排版；列口径与 stage_lines 完全一致（条形同列起点、tail 同列宽），
    两个屏之间不该换脑子。判定只来自 design_stage_state()。"""
    out = [cut(f"反代健康  {MARK[st['health_level']]} {st['health']}"
               + (f" · {st['health_extra']}" if st.get("health_extra") else ""), w)]
    if st.get("unreachable") or st.get("att") is None:
        # 反代不健康 / 窗口里根本没有这次生成：四段一律灰，别画一排 0 秒假装在看
        out.append(cut("   " + "  ".join(f"{DSEG_NAME[k]}  {'░' * SEG_BAR}" for k in DSEG_KEYS), w))
        out.append(cut(f"判断  {MARK[st['level']]} {st['why']}", w))
        return out
    att = st["att"]
    gw = st.get("gateway")
    if gw:
        cap = str(gw.get("capability") or "").split(":")[-1]
        bits = [f"{'正在跟的这次' if st['live'] else '最近一次'}",
                f"gateway {gw.get('task_id') or '—'}"]
        if cap:
            bits.append(cap)
        bits += [("未到 POST /prompt" if not gw.get("reached_prompt")
                  else "18188 无这次 /prompt 记录"), f"已用 {dur(st['total'])}"]
    else:
        pid = str((att.get("prompt_id") or ""))[:8]
        bits = [f"{'正在跟的这次' if st['live'] else '最近一次'}"]
        if pid:
            bits.append(f"prompt {pid}")
        if st.get("task_id"):
            bits.append(f"gateway {st['task_id']}")
        bits += [(f"提交 @ {time.strftime('%H:%M:%S', time.localtime(st['at']))}" if st["at"]
                  else "还没提交（Design 停在素材里）"),
                 f"落在 {st['up'] or '—'}"]
    if att["uploads"] and not gw:
        bits.append(f"素材 ×{att['uploads']}")
        if att["bad_uploads"]:
            bits.append(f"失败 ×{att['bad_uploads']}")
    if st["views"]:
        bits.append(f"产物 ×{st['views']}")
    if not gw:
        suffix = ""
        if not st["live"] and st["views"]:
            suffix = "  ✓ 产物已回传"
        elif not st["live"] and st.get("gateway_status") == "failed":
            suffix = "  ✗ 已失败"
        bits.append(f"已用 {dur(st['total'])}" + suffix)
    out.append(cut("  ".join(bits), w))
    tasks = st.get("tasks") or []
    if len(tasks) > 1:
        idx = next((i + 1 for i, t in enumerate(tasks) if t.get("selected")), 1)

        def label(t: dict) -> str:
            full = str(t.get("task_id") or t.get("prompt_id") or t.get("key") or "?")
            return full.removeprefix("tsk_")[:8]

        attention = []
        for t in tasks:
            if t.get("selected"):
                continue
            age = st["ts"] - (t.get("begin_at") or 0)
            if t.get("live") or (age <= 1800 and t.get("level") in (ERR, WARN)):
                attention.append(f"{MARK.get(t.get('level'), '·')} {label(t)}")
        extra = " · 其他 " + " ".join(attention[:4]) if attention else ""
        more = f" +{len(attention) - 4}" if len(attention) > 4 else ""
        out.append(cut(f"任务 {idx}/{len(tasks)} · [ / ] 切换{extra}{more}", w))
    out.append("─" * w)
    for k in DSEG_KEYS:
        sg, (p50, mx) = st["segs"][k], st["exp"][k]
        if sg["state"] == "done":
            bar, tail = seg_bar(sg["el"], p50), f"✓ {dur(sg['el'])}"
        elif sg["state"] == "cur":
            bar, tail = seg_bar(sg["el"], p50), f"▸ {dur(sg['el'])}"
        elif sg["state"] == "fail":
            bar, tail = seg_bar(sg["el"], p50), f"✗ {dur(sg['el'])}"
        elif sg["state"] == "hole":
            bar, tail = "░" * SEG_BAR, "边界未知"   # 并入下一段显示，明细页（d）有说明
        else:
            bar, tail = "░" * SEG_BAR, "等待"
        if k == "d1" and att["uploads"] and sg["state"] in ("done", "cur"):
            tail = f"{tail} /upload×{att['uploads']}"
        elif k == "d1" and att.get("media_events") and sg["state"] == "done":
            tail = f"{tail} 素材×{att['media_events']}"
        if k == "d3":
            if st.get("budget_source") == "cohort":
                exp = (f"同类实测 p50 {ago(p50)} / max {ago(mx)}"
                       f"（n={st.get('cohort_n', 0)} · 签名 {(att.get('sig') or '—')[:8]}）")
            else:
                exp = f"内置经验 p50 {ago(p50)} / max {ago(mx)}（借同集群 LibTV 实测）"
        else:
            exp = f"预算 p50 {dur(p50)} / max {dur(mx)}"
        # tail 定宽再拼 exp：说明列的起点由它决定，两个屏之间必须同列（中文 tail 用 cells 量）
        out.append(cut(f"{DSEG_NAME[k]}  {bar}  {pad(cut(tail, SEG_TAIL, ellipsis=False), SEG_TAIL)}{exp}", w))
    ev: list[str] = []
    if st["polls"]:
        ev.append(f"history 轮询 {st['polls']} 次"
                  + (f"（{st['polls_rate']:.1f}/s）" if st["polls_rate"] else ""))
    if st["hist_age"] is not None:
        ev.append(f"首次 /history 在 {ago(st['hist_age'])} 前")
    if st["view_age"] is not None:
        ev.append(f"最后一个 /view {ago(st['view_age'])} 前")
    if st["closed"] is not None and st["at"]:
        ev.append(f"WS 隧道在提交后 {ago((st['closed'].get('_t') or 0) - st['at'])} 断过")
    if st.get("frames"):
        ev.insert(0, f"远端帧 ×{st['frames']}"
                    + (f"（采样 {st['rsamp'][0]}/{st['rsamp'][1]}"
                       f"{(' @ ' + st['rnode']) if st.get('rnode') else ''}）"
                       if st.get("rsamp") else (f"（节点 {st['rnode']}）" if st.get("rnode") else ""))
                    + (f" · 前面排着 {st['rqr']} 路" if isinstance(st.get("rqr"), int) and st["rqr"] > 0 else ""))
    if st.get("done_at"):
        label = "gateway computed" if att.get("done_source") == "gateway.status" else "收线帧"
        ev.insert(0, f"{label} t+{dur(st['done_at'] - (att['prompt_at'] or st['done_at']))}")
    # ③ 的活性证据单独一行：轮询只证明「Design 还在等这次」，不证明那台卡在算
    head3 = ("还没开始（没有提交，谈不上远端）"
             if st["segs"].get("d3", {}).get("state") == "wait"
             else (" · ".join(ev) if ev else "没有远端活性证据"))
    out.append(cut("③ " + head3, w))
    out.append(cut(f"判断  {MARK[st['level']]} {st['why'] or '—'}", w))
    if detail and gw:
        seq = ["provider.submit.begin t+0"]
        if gw.get("compile_at"):
            seq.append(f"comfy.compile.begin t+{dur(gw['compile_at'] - st['t0'])}")
        if gw.get("end_at"):
            seq.append(f"{gw.get('phase') or 'submit.failed'} t+{dur(gw['end_at'] - st['t0'])}")
        out.append(cut("依据  " + " → ".join(seq) + "（客户端 gateway 诊断）", w))
        out.append(cut("边界  gateway 尚未把 POST /prompt 交到 18188；③/④ 保持等待，"
                       "这里的失败不是远端执行错误" if not gw.get("reached_prompt") else
                       "边界  gateway 记到 submit.begin，但 18188 没有这次 POST /prompt 的记录 →"
                       " ③ 边界未知；失败发生在 Design↔反代之间（素材暂存/转发），不是远端执行错误", w))
        if st["fails"]:
            e = st["fails"][0]
            out.append(cut(f"失败码  {e.get('msg')}：{json.dumps(e.get('data') or {}, ensure_ascii=False)[:220]}", w))
        return out
    if detail:
        seq = []
        if att["upload_end"]:
            seq.append(f"/upload/image t+{dur(att['upload_end'] - st['t0'])}")
        elif att.get("media_end"):
            seq.append(f"反代暂存素材 t+{dur(att['media_end'] - st['t0'])}"
                       f"（实测 {(att.get('media_ms') or 0) / 1000.0:.1f}s）")
        if att["prompt_at"]:
            seq.append(f"POST /prompt t+{dur(att['prompt_at'] - st['t0'])}")
        if att["done_at"]:
            label = "gateway computed" if att.get("done_source") == "gateway.status" else "远端收线"
            seq.append(f"{label} t+{dur(att['done_at'] - st['t0'])}")
        elif att["hist_at"]:
            seq.append(f"/history t+{dur(att['hist_at'] - st['t0'])}")
        if att["view_at"]:
            seq.append(f"/view t+{dur(att['view_at'] - st['t0'])}")
        out.append(cut("依据  " + " → ".join(seq), w))
        out.append(cut("边界  起点 = 事件流现推（Design 无 attempt 台账）；③ 终点优先用远端收线帧，"
                       "没有帧才退回第一个 /view；全程终点 = 最后一个 /view（入库信号 Design 侧才有）", w))
        if not st.get("frames") and not st.get("cohort_n"):
            out.append(cut("缺的  ③ 的采样 N/M、节点名、queue_remaining 与同类 p50/p90 要把只读 WS"
                           " 旁路接进 design_proxy 并 design-install-service --force 重载；"
                           "旧日志里没有这些证据", w))
        elif st.get("cohort_n"):
            out.append(cut(f"同类  台账里同签名已完 {st['cohort_n']} 次 · remote_s "
                           f"min {ago(st['cohort_min'])} / p50 {ago(st['exp']['d3'][0])}"
                           f" / max {ago(st['cohort_max'])}"
                           + ("" if st.get("budget_source") == "cohort"
                              else "（不足 3 次 → 仍用内置经验）"), w))
        if st["fails"]:
            out.append(cut("失败码  " + ", ".join(
                f"{(e.get('msg') or '')}@t+{dur((e.get('_t') or 0) - st['t0'])}"
                for e in st["fails"][:5]), w))
    return out


def design_stage_json(st: dict | None) -> dict | None:
    """snapshot --json 的 design_stage 块：与 TUI 同一份判定，不带原始事件对象。"""
    if not st:
        return None
    keep = ("health", "health_level", "health_extra", "unreachable", "live", "up", "at", "t0",
            "total", "segs", "exp", "cur", "key", "why", "level", "views", "view_at",
            "hist_age", "polls", "polls_rate", "budget_source", "cohort_n",
            "frames", "rsamp", "rnode", "rqr", "done_at", "gateway")
    out = {k: st.get(k) for k in keep}
    # 反代不健康 / 窗口里没有这次生成：四段根本没算过 cohort 与帧 → 那三格是「没有」，不是「未知」
    out["budget_source"] = st.get("budget_source") or "builtin"
    out["cohort_n"] = st.get("cohort_n") or 0
    out["frames"] = st.get("frames") or 0
    out["prompt_id"] = (st.get("att") or {}).get("prompt_id")
    out["sig"] = (st.get("att") or {}).get("sig")
    out["task_id"] = st.get("task_id") or (st.get("gateway") or {}).get("task_id")
    out["task_key"] = st.get("task_key")
    out["tasks"] = st.get("tasks") or []
    out["preflight"] = bool(st.get("gateway"))
    out["fails"] = [{"msg": e.get("msg"), "lvl": e.get("lvl"),
                     "at": round((e.get("_t") or 0) - st["t0"], 1) if st.get("t0") else None,
                     "data": e.get("data")} for e in st.get("fails") or []]
    return out


_HEALTH_CACHE = {"ts": 0.0, "checks": [], "extra": {}}
# 冷半屏的复用窗口：体检 + status() 里的「现场事实」（verify_patch、pgrep、lsof、launchctl、
# 18188 的 /system_stats，实测 0.6 s）。TUI 的 --refresh 只管热半屏，这一层单独定 —— 它变的是
# 「补丁有没有漂、服务在不在、远端显存多少」，不是「这次生成走到哪」。
COLD_TTL = 30.0
_COLD_STATUS: dict = {"ts": 0.0, "st": None}


def status_cached(extra: dict, ttl: float, force: bool = False) -> dict:
    """TUI 专用：ttl<=0（snapshot 这类一次性命令）一律现跑，force（按 r）绕过复用。"""
    now = time.monotonic()
    c = _COLD_STATUS
    if (ttl > 0 and not force and not no_cache()
            and c["st"] is not None and now - c["ts"] <= ttl):
        return c["st"]
    st = status(ups=extra["upstreams"], bs=extra.get("bundles"), attempts=extra.get("recent"))
    c.update(ts=now, st=st)
    return st


def doctor_cached(ttl: float, force: bool = False) -> tuple[list[dict], dict, float]:
    """TUI 专用：整份体检按 ttl 缓存；锚点与远端探测另有更细的失效判据（指纹 / 退避）。"""
    now = time.monotonic()
    force = force or no_cache()
    age = now - _HEALTH_CACHE["ts"]
    if not force and _HEALTH_CACHE["checks"] and age <= ttl:
        checks = _HEALTH_CACHE["checks"]
        extra = _HEALTH_CACHE["extra"]
    else:
        checks, extra = doctor(force=force)
        _HEALTH_CACHE.update(ts=now, checks=checks, extra=extra)
        age = 0.0
    checks = [c for c in checks if c["name"] != "正在生成的任务"]
    rows = task_rows(limit=200)
    running = running_tasks(rows)
    checks.append({"name": "正在生成的任务",
                   "level": INFO if running else OK,
                   "detail": f"{len(running)} 个 running / 共 {len(rows)} 个 attempt",
                   "hint": "有 running 时不要 pkill shim，也不要 --deploy/重部署" if running else ""})
    return checks, {"upstreams": extra["upstreams"], "bundles": extra.get("bundles"),
                    "recent": rows[:6], "rows": rows, "running": running}, age


def screen(since: str = "30m", want: tuple = ("shim", "proxy", "main"),
           ev_max: int = 10, level: str = "", noise: bool = False,
           health_ttl: float = 0.0, force_health: bool = False) -> dict:
    health_age = 0.0
    if health_ttl > 0 or force_health:
        checks, extra, health_age = doctor_cached(health_ttl, force_health)
    else:
        checks, extra = doctor()
    # 一屏只跑一次副本发现 / 台账读取 / 远端探测
    st = status_cached(extra, health_ttl, force_health)
    # 灯必须常亮：shim/proxy 两条流始终解析给心跳用，不受 --src / --level 过滤影响，
    # 否则「只看 main」会让 shim 灯变成「没证据」，看起来像挂了。
    files = sources(sorted(set(("shim", "proxy")) | set(want)))
    since_ts = since_iso(since)
    # 每个源只解析一遍：shim/proxy 既供心跳又进时间线，解析两遍等于每 tick 多读多解一遍日志尾部
    parsed = {k: parse_events(files.get(k, []), since_ts) for k in files}
    key = lambda e: (e.get("_t", 0.0), e.get("seq", 0))
    hb_evs = sorted([e for k in ("shim", "proxy") for e in parsed.get(k, [])], key=key)
    all_evs = sorted([e for k in want for e in parsed.get(k, [])], key=key)
    window_err = sum(1 for e in all_evs if str(e.get("lvl")) == "error")
    window_warn = sum(1 for e in all_evs if str(e.get("lvl")) == "warn")
    evs = all_evs
    if level:
        evs = [e for e in evs if LVL_ORDER.get(str(e.get("lvl")), 1) >= LVL_ORDER[level]]
    hidden = 0
    if not noise:
        before = len(evs)
        evs = [e for e in evs if not is_noise_event(e)]
        hidden = before - len(evs)
    # 五段视图不受 --src / --level / --since 影响：一次生成 3 分钟起步，30m 显示窗口经常只
    # 装得下它的尾巴，段边界（attestation.sent、prompt.submitted）就在窗口外。
    # tail_events 已按 (inode, 偏移) 缓存整段尾部，这里只是把同一批已解析事件再过滤排序一遍。
    stage_evs: list[dict] = []
    if extra.get("rows"):
        sf = sources(["shim", "main"])
        stage_evs = sorted([e for k in ("shim", "main")
                            for e in parse_events(sf.get(k, []), 0.0)], key=key)
    # Design 四段同理：段边界（POST /prompt、/upload/image）经常落在 --since 显示窗之外，
    # 且折叠（ws.open/closed、静态 GET）只是展示层，判定必须吃全量事件流。
    design_evs: list[dict] = []
    design_gw_evs: list[dict] = []
    if "design" in want:
        df = sources(["design"])
        design_evs = sorted([e for fs in df.values() for e in parse_events(fs, 0.0)], key=key)
        gf = sources(["gateway"]).get("gateway", [])[:2]
        design_gw_evs = sorted([e for e in parse_events(gf, 0.0)], key=key)
    return {"ts": time.time(), "since": since, "ev_max": ev_max, "want": list(want),
            "level": level, "checks": checks, "extra": extra, "status": st,
            "events": evs, "hb": hb_evs, "noise": noise, "hidden_noise": hidden,
            "stage_evs": stage_evs, "design_evs": design_evs,
            "design_gw_evs": design_gw_evs,
            "window_err": window_err, "window_warn": window_warn,
            "health_age": health_age}


def view_health(s: dict, design_only: bool) -> tuple[int, int, int, int]:
    """返回当前视图的 (err, warn, LibTV err, LibTV warn)。"""
    checks = s["checks"]
    ltv_err = sum(1 for c in checks if c["level"] == ERR)
    ltv_warn = sum(1 for c in checks if c["level"] == WARN)
    if not design_only:
        return ltv_err, ltv_warn, ltv_err, ltv_warn
    # Design 视图只看共享远端与 18188；LibTV 本体收成一行全局摘要，不把无关检查算进来。
    relevant = [c for c in checks if c["name"].startswith("远端 ")]
    err = sum(1 for c in relevant if c["level"] == ERR)
    warn = sum(1 for c in relevant if c["level"] == WARN)
    d = s["status"].get("design") or {}
    if d.get("responding") and not d.get("managed"):
        # 未运行是独立产品线的正常停止态；端口上有非我方后端才需要提示归属。
        warn += 1
    return err, warn, ltv_err, ltv_warn


def check_line(c: dict, w: int, pad_to: int = 30) -> list[str]:
    """一条体检判定（+ hint 另起一行）。摘要页与明细页共用，别写出两种文案。"""
    out = [cut(f" {MARK[c['level']]} {pad(c['name'], pad_to)} {c['detail']}", w)]
    if c.get("hint"):
        out.append(cut(f"   ↳ {c['hint']}", w))
    return out


def drill_json_lines(e: dict, width: int) -> list[str]:
    blob = json.dumps(e, ensure_ascii=False)
    return [("  ↳ " if i == 0 else "     ") + ln
            for i, ln in enumerate(wrap(blob, max(10, width)))]


def design_block(d: dict, w: int) -> list[str]:
    """Design 视图的状态明细：它就是那一页的「三盏灯」，所以留在主屏。"""
    rt = d.get("routes") or {}
    out = ["Design 通路（独立产品线；不使用 LibTV attempt 台账）"]
    if d.get("responding"):
        ownership = "我方反代" if d.get("managed") else "非我方托管状态"
        out.append(cut(f" {MARK[OK if d.get('managed') else WARN]} 18188 响应正常"
                       f" · pid {','.join(map(str, d.get('pids') or [])) or '—'} · {ownership}", w))
    else:
        out.append(cut(f" {MARK[INFO]} 18188 未运行 · python3 ctl.py design-up 启动"
                       "（不随 libtv-h3 自动启动）", w))
    out.append(cut(f" backend  {d.get('version') or '—'} / {d.get('buildId') or '—'}"
                   f" · managedBy={d.get('managedBy') or '—'}"
                   + (" · ⚠️ backend-state 记录值过期（现役 pid 见上）"
                      if d.get("stateStale") else ""), w))
    out.append(cut(f" 亲和     clients={rt.get('clients', 0)} prompts={rt.get('prompts', 0)}"
                   f" files={rt.get('files', 0)} names={rt.get('names', 0)}"
                   f" · last={rt.get('last') or '—'}", w))
    if rt.get("exists") and rt.get("savedAt"):
        saved = time.strftime("%H:%M:%S", time.localtime(rt["savedAt"] / 1000))
        route_state = f"已持久化 · 最近保存 {saved}"
    else:
        route_state = "尚未生成 router-routes.json（处理请求后出现）"
    out.append(cut(f" 路由     {route_state}", w))
    data_dir = str(d.get("dataDir") or "~/.hub/plugin-data/comfyui")
    data_dir = data_dir.replace(os.path.expanduser("~"), "~", 1)
    out.append(cut(f" 数据目录 {data_dir} · 日志 design-proxy.jsonl", w))
    return out


def ledger(s: dict, w: int) -> list[str]:
    """通路 1 台账 + 通路 2 comfy job + 端口：两条线的明细都归明细页（d）。"""
    st = s["status"]
    recent = s["extra"]["recent"][:5]
    left = [f"通路 1 台账（最近 {len(recent)} attempt）"]
    for r in recent:
        phase = str(r.get("phase"))
        if r.get("delivered"):
            pct = "100%"
            mark = "✓"
        elif phase == "succeeded":
            pct = "待交付"
            mark = "…"
        else:
            pct = f"{r.get('progress')}%"
            mark = "✗" if phase in ("failed", "interrupted", "cancelled", "canceled") else "—"
        left.append(f" #{r.get('ordinal'):<3} {phase:<10} {str(r.get('terminalReason')):<12}"
                    f" {pad(pct, 5)} {mark}")
    left.append(f" running: {len(s['extra']['running'])}")
    right = ["通路 2 comfy job"]
    for j in st["comfy_jobs"][:5]:
        right.append(f" {str(j['status']):<10} {j['host']}:{j['port']} out={j['outputs']}")
    col = max(46, w // 2)
    out = []
    for i in range(max(len(left), len(right))):
        a = pad(left[i] if i < len(left) else "", col)
        out.append(cut(a + (right[i] if i < len(right) else ""), w))
    out.append(cut("端口 " + " ".join(f"{p}:{','.join(map(str, v)) or '—'}"
                                     for p, v in st["ports"].items()), w))
    return out


def render(s: dict, width: int = 100, drill: int = 0,
           drill_scroll: int = 0, drill_height: int = 0, page: str = "ops") -> list[str]:
    """一屏。page="ops" = 状态 + 时间线（可钻取）；page="health" = 全量体检 + 台账明细。

    分两页是为了把高度让给时间线：状态区固定 ~20 行时，h=40 的终端只剩 8 条事件，
    而时间线恰恰是排查时信息量最大的那一段。判定仍只在 screen()/doctor() 里算，
    这里只决定「哪一页画什么」。
    """
    checks, st, evs = s["checks"], s["status"], s["events"]
    design_only = s["want"] == ["design"]
    detail = page == "health"          # 明细页画逐条判定，主屏只给一行结论（判据同一套）
    err, warn, ltv_err, ltv_warn = view_health(s, design_only)
    d = st.get("design") or {}
    out: list[str] = []
    w = max(72, width)

    tail = f"体检 {err} ERR {warn} WARN"
    product = "MiniMax Design" if design_only else "LibTV"
    head = f"{product} ↔ 4090 集群（双链路自动） · {time.strftime('%m-%d %H:%M:%S', time.localtime(s['ts']))}"
    out.append(pad(cut(head, w - cells(tail) - 1), w - cells(tail)) + tail)
    out.append("─" * w)

    hb_evs = s.get("hb") or evs                 # 心跳永远从 shim+proxy 两条流里取
    hb = {"shim": last_msg(hb_evs, "shim"), "proxy": last_msg(hb_evs, "proxy")}

    def hb_lvl(src: str) -> str:
        e = hb[src]
        if not e:
            return INFO                    # 窗口内没心跳只是「没证据」，不等于进程死了
        return OK if (s["ts"] - (e.get("_t") or 0.0)) <= 3 * HB_EVERY[src] else WARN

    stg = None if design_only else stage_state(s)
    dstg = None
    if design_only:
        # 同一份快照一帧里会被 render 多次（ev_max 适配循环 + 最终绘制）：四段判定按快照复用，
        # 只有快照对象/选中任务变了才重算（判定仍只在 design_stage_state）。
        memo = s.get("_dstg_memo")
        key = (id(s.get("design_evs")), len(s.get("design_evs") or []),
               id(s.get("design_gw_evs")), len(s.get("design_gw_evs") or []),
               s.get("design_select") or "", s.get("ts"))
        if memo and memo[0] == key:
            dstg = memo[1]
        else:
            dstg = design_stage_state(s)
            s["_dstg_memo"] = (key, dstg)
    if design_only:
        running = len(s["extra"]["running"])
        out.append(cut(f" LibTV 全局  {MARK[ERR if ltv_err else WARN if ltv_warn else OK]}"
                       f" {ltv_err} ERR · {ltv_warn} WARN · running {running}"
                       "（按 f 切回 LibTV 查看明细）", w))
    else:
        if stg:
            out.extend(stage_lines(stg, w, detail=detail))
            out.append("─" * w)
        copy_c = [pick(checks, "当前承载补丁的副本"), pick(checks, "产物 == 运行副本"),
                  pick(checks, "受管 shim")]
        copy_lvl = max((c["level"] for c in copy_c), key=lambda x: LV_ORDER[x])
        pids = st["procs"]
        if detail:
            out.append("三盏灯")
            out.append(cut("  " + "   ".join(f"{n} {MARK[l]}" for n, l in (
                ("补丁副本", copy_lvl), ("shim 心跳", hb_lvl("shim")),
                ("proxy 心跳", hb_lvl("proxy")))), w))
            for c in copy_c + [pick(checks, "通路 2 转发器"), pick(checks, "通路 2 常驻服务")]:
                out.append(cut(f" {MARK[c['level']]} {c['name']}  {c['detail']}", w))
            for src, label in (("shim", "shim 心跳"), ("proxy", "proxy 心跳")):
                e = hb[src]
                who = " ".join(map(str, pids.get(f"{src}(主程序子进程)" if src == "shim" else "proxy.py", []))) or "—"
                if not e:
                    idle = (src == "shim" and who == "—")
                    why = ("runtime 未启动（本地 H3 按需 spawn：打开画布 / 首次生成时才起，不是故障）"
                           if idle else f"{s['since']} 窗口内没有 heartbeat 事件")
                    out.append(cut(f" · {pad(label, 12)} pid {who} —— {why}", w))
                    continue
                hd = e.get("data") or {}
                cnt = (f"req={hd.get('requests')} polls={hd.get('history_polls')} backfilled={hd.get('backfilled')}"
                       f" err={hd.get('upstream_errors')}") if src == "shim" else \
                      (f"conn={hd.get('connections')} ↓{hd.get('bytes_to_client')}B"
                       f" err={hd.get('upstream_errors')} up={hd.get('uptime_s')}s")
                out.append(cut(f" {MARK[hb_lvl(src)]} {pad(label, 12)} pid {pad(who, 8)} "
                               f"{ago(s['ts'] - (e.get('_t') or s['ts']))} 前   {cnt}", w))
        else:
            # 主屏只给一行结论：逐条判定在明细页（d），页脚计数与 doctor 同源，
            # 差额由下面的「体检告警（正文没画的）」补上，不会把 WARN 藏起来。
            parts = [f"补丁副本 {MARK[copy_lvl]}", f"托管 {MARK[hb_lvl('shim')]}",
                     f"proxy {MARK[hb_lvl('proxy')]}"]
            for label, c in (("转发器", pick(checks, "通路 2 转发器")),
                             ("常驻服务", pick(checks, "通路 2 常驻服务"))):
                parts.append(f"{label} {MARK[c['level']]}")
            ages = []
            for src in ("shim", "proxy"):
                e = hb[src]
                ages.append(f"{src} " + (f"{ago(s['ts'] - (e.get('_t') or s['ts']))} 前"
                                         if e else "无心跳"))
            out.append(cut("运行环境  " + "  ".join(parts) + "    " + "  ".join(ages), w))
            ups = []
            # 远端的判据（含「显存吃紧」）只在 doctor 一处：这里按端口借用它的级别，
            # 别再定一个阈值 —— 同一事实两处判定，页脚的 ERR/WARN 计数也会对不上
            lvl_by_port: dict = {}
            for c in checks:
                if c["name"].startswith("远端 "):
                    try:
                        lvl_by_port[int(c["name"].split()[1])] = c["level"]
                    except (ValueError, IndexError):
                        pass
            for u in s["extra"]["upstreams"]:
                if not u["up"]:
                    ups.append(f"{u['port']} {MARK[ERR]} DOWN")
                    continue
                free = min((g["vram_free_gb"] for g in u["gpus"]), default=0.0)
                total = max((g["vram_total_gb"] for g in u["gpus"]), default=0.0)
                ups.append(f"{u['port']} {MARK[lvl_by_port.get(u['port'], INFO)]}"
                           f" {free:.1f}/{total:.1f} GB")
            prof = s["extra"].get("profile") or "?"
            hpairs = " ".join(f"{u['port']}@{u['host']}" for u in s["extra"]["upstreams"]
                              if u.get("host"))
            out.append(cut(f"远端 双链路自动（偏好 {PROFILE_LABEL.get(prof, prof)} · {hpairs} · 只读 /system_stats）  "
                           + "  ".join(ups), w))

    if design_only or detail:
        prof = s["extra"].get("profile") or "?"
        hpairs = " ".join(f"{u['port']}@{u['host']}" for u in s["extra"]["upstreams"]
                          if u.get("host"))
        out.append(f"远端 双链路自动（偏好 {PROFILE_LABEL.get(prof, prof)} · {hpairs} · 只读 /system_stats）")
        for u in s["extra"]["upstreams"]:
            if not u["up"]:
                out.append(cut(f" {u['port']}  ✗ DOWN {u['error']}", w))
                continue
            free = min((g["vram_free_gb"] for g in u["gpus"]), default=0.0)
            total = max((g["vram_total_gb"] for g in u["gpus"]), default=0.0)
            out.append(cut(f" {u['port']}  {str(u['version']):<8s}{vbar(free, total)}"
                           f" {free:>5.1f}/{total:.1f} GB" + ("  ⚠ 吃紧" if free < 10 else ""), w))

    if design_only:
        # Design 那一屏的主角是「这次生成卡在哪段」；反代健康退成四段块的第一行灯，
        # 归属/亲和/路由这些「体检」明细归明细页（d）。
        out.append("─" * w)
        if dstg:
            s["_design_tasks"] = dstg.get("tasks") or []
            out.extend(design_stage_lines(dstg, w, detail=detail))
            out.append("─" * w)

    if not design_only:
        if d.get("responding"):
            who = ("managedBy=" + str(d.get("managedBy"))) if d.get("managed") else "非我方反代（真实后端？）"
            out.append(cut(f" {MARK[OK if d.get('managed') else INFO]} Design 18188  "
                           f"pid {d.get('pid') or '—'} · base={d.get('base') or '?'} · {who}", w))
        else:
            out.append(cut(f" {MARK[INFO]} Design 18188  没在跑（独立产品线，ctl design-up 起）", w))
        # 底栏计数覆盖了 doctor 的全部判定，正文只画其中几项 —— 差额必须显式列出，
        # 否则「1 WARN」会变成一个在屏幕上无从对应的事实（判据与文案仍归 doctor）。
        misses = undrawn_warns(checks)
        if misses:
            out.append(cut("体检告警（正文没画的；按 d 看全量）", w))
            for c in misses:
                out.extend(check_line(c, w))

    # 明细页（d）：全量体检 + 台账/端口。主屏不放这些，把高度让给时间线。
    if page == "health":
        out.append("─" * w)
        out.append(cut(f"体检全部判定（{len(checks)} 项 · 与页脚计数同源；判据只在 doctor）", w))
        for c in checks:
            out.extend(check_line(c, w))
        out.append("─" * w)
        if design_only:
            out.extend(design_block(d, w))
        else:
            out.extend(ledger(s, w))
    elif design_only:
        out.append(cut("（按 d：归属、亲和、路由与数据目录明细）", w))

    if page != "health":
        tl = evs[-s["ev_max"]:][::-1]
        out.append("─" * w)
        title = (f"时间线（{s['since']} · {'+'.join(s['want'])}"
                 f"{' · ≥' + s['level'] if s['level'] else ''}")
        if s.get("hidden_noise"):
            title += f" · 折叠高频/连接 {s['hidden_noise']}"
        out.append(cut(title + f" · 可见 {len(evs)} / 显示 {len(tl)}）", w))
        for i, e in enumerate(tl, 1):
            out.append(cut(f" {i:>2} {fmt_event(e, width=max(24, w - 6))}", w))
        if drill and 1 <= drill <= len(tl):
            dlines = drill_json_lines(tl[drill - 1], max(10, w - 6))
            if drill_height > 0:
                viewport = max(1, drill_height - 1)
                start = max(0, min(drill_scroll, max(0, len(dlines) - viewport)))
                end = min(len(dlines), start + viewport)
                out.append(cut(f"  ↳ #{drill} JSON {start + 1}-{end}/{len(dlines)}"
                               " · ↑↓/jk 滚动 · Esc 收起", w))
                dlines = dlines[start:end]
            for ln in dlines:
                out.append(cut(ln, w))
    out.append("─" * w)
    if design_only:
        foot = "Design 独立产品线 · 不使用 LibTV attempt 台账"
    else:
        foot = ("可安全重部署" if not s["extra"]["running"]
                else f"⚠ {len(s['extra']['running'])} 个 running —— 别 pkill shim / 别 --deploy")
    health_icon = ERR if err else WARN if warn else OK
    out.append(cut(f"{MARK[health_icon]} 体检 {err} ERR / {warn} WARN"
                   f" · 窗口 {s.get('window_err', 0)} ERR / {s.get('window_warn', 0)} WARN"
                   f" · {foot}", w))
    out.append("")
    return out


def do_snapshot(args) -> int:
    s = screen(args.since, tuple(re.split(r"[,\s]+", args.src)), args.events, args.level,
               getattr(args, "noise", False))
    s["design_select"] = getattr(args, "task", "") or ""
    design_only = s["want"] == ["design"]
    err, warn, ltv_err, ltv_warn = view_health(s, design_only)
    if args.json:
        print(json.dumps({"ts": s["ts"], "since": s["since"], "want": s["want"],
                          "err": err, "warn": warn,
                          "libtv_err": ltv_err, "libtv_warn": ltv_warn,
                          "window_err": s["window_err"], "window_warn": s["window_warn"],
                          "running": len(s["extra"]["running"]),
                          "noise": s["noise"], "hidden_noise": s["hidden_noise"],
                          "checks": s["checks"], "procs": s["status"]["procs"],
                          "ports": s["status"]["ports"],
                          "profile": s["extra"].get("profile"),
                          "profile_label": s["extra"].get("profile_label"),
                          "upstreams": s["extra"]["upstreams"],
                          "design": s["status"].get("design"),
                          "attempts": s["extra"]["recent"], "comfy_jobs": s["status"]["comfy_jobs"],
                          # 五段判定与 TUI 同一套（stage_state），AI 不必自己从事件流里推
                          "stage": None if design_only else stage_json(stage_state(s)),
                          # Design 四段同理（design_stage_state），没有台账就没有同类分布
                          "design_stage": (design_stage_json(design_stage_state(s))
                                           if design_only else None),
                          "events": s["events"][-args.events:][::-1]},
                         ensure_ascii=False, indent=2))
        return 1 if err else 0
    for ln in render(s, args.width, args.inspect):
        print(ln)
    return 1 if err else 0


def do_tui(args) -> int:
    """curses 薄壳：数据全部来自 screen()，展示不额外判定。"""
    import curses

    want = re.split(r"[,\s]+", args.src)
    ev_max, level, noise = args.events, args.level, bool(getattr(args, "noise", False))
    drill = drill_scroll = 0
    page, top = "ops", 0                    # ops = 状态 + 时间线；health = 全量体检 + 台账明细
    design_sel = getattr(args, "task", "") or ""
    act_note = ""                            # 写操作（u 改偏好链路）的一句话结论
    order = [["shim", "proxy", "main"], ["design"], ["shim"], ["proxy"], ["main"]]

    def loop(stdscr):
        nonlocal want, ev_max, level, drill, drill_scroll, noise, page, top, design_sel, act_note
        stdscr.keypad(True)
        try:
            curses.curs_set(0)               # 有些 pty（`script`、TERM=dumb）不支持隐藏光标
        except curses.error:
            pass
        colored = curses.has_colors()
        if colored:
            try:
                curses.start_color()
                curses.use_default_colors()
                curses.init_pair(1, curses.COLOR_GREEN, -1)
                curses.init_pair(2, curses.COLOR_YELLOW, -1)
                curses.init_pair(3, curses.COLOR_RED, -1)
            except curses.error:         # 老/怪终端：退回纯符号，别让上色把 TUI 拖死
                colored = False

        def attr_for(ln: str) -> int:
            if not colored:
                return 0
            if re.search(r"\d{2}:\d{2}:\d{2}\.\d{3}\s+error\s+", ln):
                return curses.color_pair(3)
            if re.search(r"\d{2}:\d{2}:\d{2}\.\d{3}\s+warn\s+", ln):
                return curses.color_pair(2)
            head = ln.lstrip()[:1]
            if head == "✗":
                return curses.color_pair(3)
            if head == "⚠":
                return curses.color_pair(2)
            if head == "✓":
                return curses.color_pair(1)
            return 0

        # 取数搬进后台线程：一屏要读 30 MB 日志尾部、还要跑体检（实测 0.9–8.2 s，远端不可达
        # 时更久）。同步做就是把画面按在那里、按键只进缓冲 —— 那正是「数据显示得慢」。
        # 现在主线程只画最近一份快照，取数按 refresh 节奏自己跑，按键（r/f/w/n）直接把它叫醒。
        # refresh 只管「热」的那半屏（日志游标 + 台账）；体检与进程/服务现场按 COLD_TTL 复用，
        # 所以调小 refresh 不会把 verify_patch / lsof / launchctl / 远端探测按频率放大。
        refresh_every = max(2, args.refresh)
        lock = threading.Lock()
        # want/level/noise/ev_max 走闭包（取数时现读）；这里只放「连体检缓存也作废」的请求
        ui = {"force_health": True}
        latest: dict = {"s": None, "busy": True, "err": ""}
        stop, wake = threading.Event(), threading.Event()

        def fetch_once() -> None:
            with lock:
                force_health = ui["force_health"]
                ui["force_health"] = False
                latest["busy"] = True          # 别只让第一帧知道自己还在取数
            try:
                snap = screen(args.since, tuple(want), ev_max, level, noise,
                              health_ttl=COLD_TTL, force_health=force_health)
            except Exception as exc:                       # noqa: BLE001 - 取数崩了别把界面带走
                with lock:
                    latest.update(busy=False, err=f"取数失败：{type(exc).__name__}: {exc}")
                return
            with lock:
                latest.update(s=snap, busy=False, err="")

        def worker() -> None:
            # 绝对 deadline 排程：「取完再等 refresh」会让实际周期变成 refresh + 取数耗时，
            # refresh 调小之后那点漂移就开始被眼睛看出来（10 s 的档上还看不出来）。
            while not stop.is_set():
                fetch_once()
                due = time.monotonic() + refresh_every
                while not stop.is_set():
                    left = due - time.monotonic()
                    if left <= 0 or wake.wait(left):
                        wake.clear()
                        break

        threading.Thread(target=worker, name="h3-tui-fetch", daemon=True).start()

        s = None
        while True:
            h, wd = stdscr.getmaxyx()
            with lock:
                s, busy, fetch_err = latest["s"], latest["busy"], latest["err"]
            if s is None:                                  # 第一屏还在取数：别画半屏空白
                stdscr.erase()
                try:
                    stdscr.addstr(0, 0, cut("取数中…（体检 + 日志尾部；按 q 退出）", wd - 1))
                    if fetch_err:
                        stdscr.addstr(1, 0, cut(fetch_err, wd - 1), attr_for("✗"))
                except curses.error:
                    pass
                stdscr.timeout(200)
                if stdscr.getch() in (ord("q"), 27):
                    stop.set()
                    wake.set()
                    return 0
                continue

            # 屏幕不够高就先少画时间线；钻取 JSON 使用剩余高度，并在窗口内滚动。
            # 先给时间线让路（状态区行数固定，事件才是排查时要看的东西）；
            # ev_max 砍到底还装不下就整段可滚 —— 页脚常驻，不静默截断。
            body_h = max(1, h - 2)
            s["ev_max"] = ev_max
            s["design_select"] = design_sel
            for _ in range(6):
                base = render(s, wd - 1, 0, 0, 0, page)
                if page != "ops" or len(base) <= body_h or s["ev_max"] <= 2:
                    break
                s["ev_max"] = max(2, s["ev_max"] - (len(base) - body_h))

            # 钻取窗口优先占位：原先「没有剩余高度就把钻取丢掉」在短终端里表现为
            # 按 1-0 没反应。现在正文保底 MIN_BODY 行，其余给钻取，正文不够就滚。
            show_drill = drill if page == "ops" else 0
            drill_height = 0
            if show_drill:
                tl = s["events"][-s["ev_max"]:][::-1]
                if not 1 <= drill <= len(tl):
                    drill = drill_scroll = 0
                    show_drill = 0
                else:
                    drill_height = max(4, min(DRILL_H, body_h - MIN_BODY))
            lines = render(s, wd - 1, show_drill, drill_scroll, drill_height, page)
            head, foot = lines[:len(lines) - FOOT], lines[len(lines) - FOOT:]
            room = max(1, body_h - len(foot))
            top_max = max(0, len(head) - room)
            top = max(0, min(top, top_max))
            lines = head[top:top + room] + foot

            stdscr.erase()
            for y, ln in enumerate(lines[:body_h]):
                try:
                    stdscr.addstr(y, 0, cut(ln, wd - 1), attr_for(ln))
                except curses.error:
                    pass
            # 只在真的放不下时才提滚动，别把「↑↓ 能按」做成常驻噪音
            tag = (f" ↕ {top + 1}-{min(top + room, len(head))}/{len(head)} ↑↓"
                   if top_max else "")
            if page == "health":
                hint1 = f"{tag}    ↑/↓ j/k 滚动    Home/End 顶/底    d 回主屏    q 退出"
            elif drill:
                hint1 = (f"{tag}    ↑/↓ j/k {'正文滚动' if top_max else 'JSON 滚动'}"
                         "    PgUp/PgDn JSON 翻页    1-0 切换    Esc 收起    d 明细    q 退出")
            else:
                hint1 = (f"{tag}    r 刷新    f 切源    w 事件级别    n 全部:{'开' if noise else '关'}"
                         "    +/- 条数    1-0 钻取    u 偏好链路    d 明细    q 退出"
                         + ("    [/] 切任务" if s["want"] == ["design"]
                            and len(s.get("_design_tasks") or []) > 1 else ""))
            age = s.get("health_age") or 0.0
            health = "刚刚" if age < 1 else f"{int(age)}s 前"
            data_age = max(0.0, time.time() - (s.get("ts") or 0.0))
            hint2 = (f" 当前 {'+'.join(want)} · 上游 {s['extra'].get('profile') or '?'}"
                     f" · 级别 {level or '全部'} · 体检 {health}"
                     f" · 数据 {int(data_age)}s 前 · 每 {refresh_every}s"
                     + (" · 取数中…" if busy else "")
                     + (f" · {cut(fetch_err, 30)}" if fetch_err else "")
                     + (f" · {cut(act_note, 70)}" if act_note else ""))
            for y, hint in ((max(0, h - 2), hint1), (max(0, h - 1), hint2)):
                try:
                    stdscr.addstr(y, 0, pad(cut(hint, wd - 1), wd - 1), curses.A_REVERSE)
                except curses.error:
                    pass
            stdscr.refresh()

            # 画面与取数解耦：短超时轮询按键，取数线程到点或被叫醒才重算；
            # 快照没变也没按键就只睡觉，不每 250 ms 重画整屏（旧版空转重画会把按键拖进缓冲）
            stdscr.timeout(250)
            while True:
                k = stdscr.getch()
                if k != -1:
                    break
                with lock:
                    if (latest["s"] is not s or latest["busy"] != busy
                            or latest["err"] != fetch_err):
                        break
            if k == -1:
                continue
            if k == curses.KEY_RESIZE:
                continue
            if k == ord("q"):
                stop.set()
                wake.set()
                err, _, _, _ = view_health(s, s["want"] == ["design"])
                return 1 if err else 0
            if k == 27:
                if page == "health":
                    page, top = "ops", 0
                    continue
                if drill:
                    drill = drill_scroll = 0
                    continue
                stop.set()
                wake.set()
                err, _, _, _ = view_health(s, s["want"] == ["design"])
                return 1 if err else 0
            if k in (curses.KEY_UP, ord("k")):
                if drill and not top_max:      # 页面装得下时，箭头仍归钻取窗口（老手感不变）
                    drill_scroll = max(0, drill_scroll - 1)
                else:
                    top -= 1
            elif k in (curses.KEY_DOWN, ord("j")):
                if drill and not top_max:
                    drill_scroll += 1
                else:
                    top += 1
            elif k == curses.KEY_PPAGE:
                if drill:
                    drill_scroll = max(0, drill_scroll - max(3, drill_height - 1))
                else:
                    top -= max(1, room - 1)
            elif k == curses.KEY_NPAGE:
                if drill:
                    drill_scroll += max(3, drill_height - 1)
                else:
                    top += max(1, room - 1)
            elif k == curses.KEY_HOME:
                top = 0
            elif k == curses.KEY_END:
                top = top_max
            elif k in (ord("["), ord("]")) and s["want"] == ["design"]:
                tasks = s.get("_design_tasks") or []
                if len(tasks) > 1:
                    cur = next((i for i, t in enumerate(tasks) if t.get("selected")), 0)
                    delta = -1 if k == ord("[") else 1
                    design_sel = tasks[(cur + delta) % len(tasks)]["key"]
                    top = 0
            elif k == ord("d"):
                # 主屏（状态 + 时间线）⇄ 明细页（全量体检 + 台账/comfy job/端口）
                page, top = ("ops" if page == "health" else "health"), 0
                drill = drill_scroll = 0
            elif k == ord("r"):
                with lock:
                    ui["force_health"] = True        # 连锚点指纹与远端退避一起作废
                wake.set()
            elif k == ord("f"):
                want = order[(order.index(want) + 1) % len(order)] if want in order else order[0]
                drill = drill_scroll = 0
                wake.set()
            elif k == ord("w"):
                level = "" if level == "warn" else "warn"
                drill = drill_scroll = 0
                wake.set()
            elif k == ord("n"):
                noise = not noise
                drill = drill_scroll = 0
                wake.set()
            elif k == ord("u"):
                # TUI 里唯一的写操作热键：改偏好链路。判据与执行都在 upstream_switch()，
                # 与 python3 ctl.py upstream set 同一份实现 —— 按钮不是第二套逻辑。
                nxt = "lan" if upstream_state()["profile"] == "wan" else "wan"
                log = os.path.join(LOGS, "upstream-switch.log")
                try:
                    upstream_switch(nxt, log_path=log)     # 静默：子进程输出进日志，别搅画面
                    act_note = f"偏好链路已设为 {nxt}（{PROFILE_LABEL[nxt]}）· 过程见 {log}"
                except Refused as exc:
                    act_note = f"拒绝切换 {nxt}：{exc}"
                except Exception as exc:                   # noqa: BLE001 - 别让一次切换把界面带走
                    act_note = f"切换 {nxt} 失败：{type(exc).__name__}: {exc}"
                drill = drill_scroll = 0
                top = 0
                with lock:
                    ui["force_health"] = True              # 档案换了 = 远端三盏灯的地址也换了
                wake.set()
            elif k in (ord("+"), ord("=")):
                ev_max = min(40, ev_max + 5)
                drill = drill_scroll = 0
            elif k in (ord("-"), ord("_")):
                ev_max = max(4, ev_max - 5)
                drill = drill_scroll = 0
            elif ord("0") <= k <= ord("9"):
                n = (k - ord("0")) or 10        # 0 键 = 第 10 条（默认 ev_max=10）
                drill, drill_scroll = (0, 0) if drill == n else (n, 0)

    try:
        return curses.wrapper(loop)
    except KeyboardInterrupt:
        return 0


# ───────────────────────── 写操作层（build / up / launch / down / rollback）
# 每条 §8.6 的安全规则都落成一个函数，调用点只有一句，规则不会因为换人调用而漏掉。

class Refused(Exception):
    """前置断言不满足 → 拒绝执行（exit 1，不是 traceback）。"""


def step(plan: list[dict], argv: list[str], why: str) -> None:
    """只登记，不执行：--dry-run 打印的就是这份 plan，所以它必须是真实会跑的命令。"""
    plan.append({"cmd": " ".join(argv), "why": why})


def managed_pids() -> list[int]:
    return pgrep(r"python_embeded/python\.exe")


def script_pids(targets: list) -> list:
    """只认 Python 解释器 argv[1] 是这些脚本的进程，不匹配编辑器或其他项目。
    别改回 pgrep 正则：pgrep 用 POSIX ERE，`(?:a|b)` 会 `repetition-operator operand invalid`
    直接编译失败 → 判据恒空（曾把「代理在跑」判成没在跑）。"""
    want = []
    for t in targets:                       # ps 打的是原始 argv，仓库/临时目录可能带符号链接
        for form in (t, os.path.realpath(t)):   # （/var → /private/var），两种形态都要认
            if form not in want:
                want.append(form)
    try:
        out = subprocess.run(["ps", "-axo", "pid=,command="],
                             capture_output=True, text=True, timeout=10)
    except Exception:                                          # noqa: BLE001
        return []
    pids = []
    for line in out.stdout.splitlines():
        try:
            pid_text, command = line.strip().split(None, 1)
            pid = int(pid_text)
            interpreter, rest = command.split(None, 1)
        except (ValueError, IndexError):
            continue
        if not os.path.basename(interpreter).lower().startswith("python"):
            continue
        # ps 不会给带空格的 argv 加引号（SERVICE_DIR 就有 "Application Support"），
        # 因此不能 shlex.split 后取 argv[1]；脚本路径在解释器之后，按完整路径前缀匹配。
        if any(rest == t or rest.startswith(t + " ") for t in want):
            pids.append(pid)
    return sorted(set(pids))


def proxy_pids(include_service: bool = True) -> list[int]:
    targets = [PROXY_SRC]
    if include_service:
        targets.append(os.path.join(SERVICE_DIR, "proxy.py"))
    return script_pids(targets)


# 通路 2 的常驻形态：LaunchAgent。ctl up 起的进程再「脱离」也仍是我方临时手笔，
# 重启就没了；服务化之后开机自启、崩了 launchd 自动拉，且不再依赖任何 AI 会话的生命周期。
LAUNCH_AGENTS = os.path.expanduser("~/Library/LaunchAgents")
SERVICE_LABEL = "com.libtv.h3-proxy"
SERVICE_PLIST = os.path.join(LAUNCH_AGENTS, SERVICE_LABEL + ".plist")
# 服务必须跑在受管目录里，不能直接跑仓库路径：~/Documents 归 TCC 管，
# launchd 起的后台进程没有「文稿文件夹」授权 → 实测 `can't open file …/runtime/proxy.py:
# [Errno 1] Operation not permitted`，KeepAlive 于是变成每 15 s 一次的失败重试。
SERVICE_DIR = os.path.join(MANAGED, "proxy")
SERVICE_FILES = {"proxy.py": PROXY_SRC, "shim.py": SHIM_SRC}   # proxy.py 会 import shim，两个都得在


def files_drift(dst_dir: str, files: dict) -> list:
    """受管副本与工作区的 sha 差异；`launchctl` 只看进程，副本过期只能按文件判。"""
    return [n for n, src in files.items()
            if not os.path.isfile(os.path.join(dst_dir, n))
            or sha(os.path.join(dst_dir, n)) != sha(src)]


def deploy_files(dst_dir: str, files: dict) -> list:
    os.makedirs(dst_dir, exist_ok=True)
    done = []
    for name, src in files.items():
        with open(src, "rb") as fh:
            body = fh.read()
        tmp = os.path.join(dst_dir, name + ".tmp")
        with open(tmp, "wb") as fh:
            fh.write(body)
        os.replace(tmp, os.path.join(dst_dir, name))       # 先落临时文件再换，别留半个文件
        os.chmod(os.path.join(dst_dir, name), 0o600)
        done.append(name)
    return done


def service_drift() -> list:
    return files_drift(SERVICE_DIR, SERVICE_FILES)


def deploy_service_files() -> list:
    return deploy_files(SERVICE_DIR, SERVICE_FILES)


def service_domain() -> str:
    return f"gui/{os.getuid()}"


def launchd_loaded(label: str) -> tuple:
    """`launchctl print` 是权威判据；`launchctl list` 只给一行，看不到没加载的 job。"""
    r = subprocess.run(["launchctl", "print", f"{service_domain()}/{label}"],
                       capture_output=True, text=True)
    if r.returncode == 0:
        pid = next((ln.split("=")[-1].strip() for ln in r.stdout.splitlines()
                    if ln.strip().startswith("pid =")), "-")
        return True, f"pid {pid}"
    return False, (r.stderr or r.stdout).strip().splitlines()[-1][:120]


def launchd_kickstart(label: str) -> subprocess.CompletedProcess:
    return subprocess.run(["launchctl", "kickstart", "-k", f"{service_domain()}/{label}"],
                          capture_output=True, text=True)


def launchd_bootstrap(plist: str) -> tuple[int, str]:
    """bootstrap 在受限上下文里会回 `Bootstrap failed: 5` → 退回 `load -w`。"""
    r = subprocess.run(["launchctl", "bootstrap", service_domain(), plist],
                       capture_output=True, text=True)
    if r.returncode and "already" not in (r.stderr or "").lower():
        r2 = subprocess.run(["launchctl", "load", "-w", plist], capture_output=True, text=True)
        if r2.returncode:
            return 1, f"bootstrap={r.stderr.strip()[:120]} load={r2.stderr.strip()[:120]}"
    return 0, ""


def launchd_bootout(label: str) -> None:
    subprocess.run(["launchctl", "bootout", f"{service_domain()}/{label}"],
                   capture_output=True, text=True)


def service_loaded() -> tuple:
    return launchd_loaded(SERVICE_LABEL)


def service_plist() -> dict:
    return {
        "Label": SERVICE_LABEL,
        "ProgramArguments": [sys.executable, os.path.join(SERVICE_DIR, "proxy.py"), "--multi"],
        "RunAtLoad": True,
        "KeepAlive": True,                    # 崩了/被杀都要拉回来（ThrottleInterval 防打转）
        "ThrottleInterval": 15,
        "WorkingDirectory": SERVICE_DIR,
        "StandardOutPath": os.path.join(LOGS, "proxy.out.log"),
        "StandardErrorPath": os.path.join(LOGS, "proxy.err.log"),
        # 钉死日志目录：launchd 环境里没有我们的 shell 变量，不钉就会漂到别处
        "EnvironmentVariables": {"H3_LOG_DIR": LOGS,
                                 "PATH": os.environ.get("PATH", "/usr/bin:/bin")},
    }


def service_state() -> tuple[bool, bool, str]:
    inst = os.path.isfile(SERVICE_PLIST)
    if not inst:
        return False, False, "未安装（通路 2 靠手工 ctl up，重启后不会自启）"
    loaded, note = service_loaded()
    return inst, loaded, (f"已加载 {note}" if loaded else f"plist 在但没加载：{note}")


def assert_no_running(what: str) -> list[dict]:
    run = running_tasks()
    if run:
        raise Refused(
            f"{len(run)} 个 attempt 未落终态 → 拒绝 {what}"
            f"（running 时重载运行体会把任务打成 H3_INTERRUPTED / runtime-crashed）。\n"
            "  在跑的：" + "; ".join(f"#{r.get('ordinal')} {r.get('phase')} {r.get('stage')} {r.get('progress')}%"
                                    for r in run[:4])
            + "\n  等它到终态（python3 ctl.py tail --src shim,main --follow），或先取消任务")
    return run


def gate_deploy(why: str, b: dict | None = None) -> None:
    """覆盖副本前必须过两道闸：无 running + 该副本已退出。b 不给就是「正在跑的/最新的副本」。"""
    assert_no_running(why)
    b = active_bundle() if b is None else b
    if b and b["pids"]:
        raise Refused(f"{os.path.basename(b['path'])} 正在跑（pid {', '.join(map(str, b['pids']))}）"
                      f" → 拒绝 {why}：改 asar 不会重载，只会把副本改成半套状态")


def bundle_at(path: str) -> dict | None:
    """把任意 app 路径归一到 bundles() 的发现结果（realpath，/tmp 与 /private/tmp 同一个副本）。"""
    want = os.path.realpath(path)
    return next((b for b in bundles() if b["path"] == want), None)


def patched_bundles() -> list[dict]:
    """只认锚点判定为 PATCHED 的副本：vendor 回滚后的副本仍叫 LibTV-*.app，但补丁已经没了。"""
    bs = bundles()
    if not bs:
        return []
    rep = anchors_report([b["asar"] for b in bs])
    out = []
    for b in bs:
        blob = (rep.get("targets") or {}).get(b["asar"]) or {}
        st = {k: v for k, v in (blob.get("anchors") or {}).items()
              if not k.startswith("受管 python.exe")}
        if st and all(v in ("PATCHED", "OK") for v in st.values()):
            out.append(b)
    return out


def app_pid(bundle: str, timeout: float = 180.0) -> int | None:
    """open 是异步的：等主进程真的按可执行路径出现，别把「命令返回 0」当成「app 起来了」。

    可执行文件名是 ``LibTV Desktop``（带空格），所以**不能**给模式加 ``$`` 锚：
    ``…/Contents/MacOS/LibTV$`` 永远匹配不上 → 会把成功的启动误判成失败。
    与 ``bundles()`` 用同一个前缀，取最小 pid（主进程先于 helper/utilityProcess 出现）。
    """
    pat = re.escape(bundle) + r"/Contents/MacOS/LibTV"
    until = time.time() + timeout
    while time.time() < until:
        pids = pgrep(pat)
        if pids:
            return pids[0]
        time.sleep(0.5)
    return None


def wait_ports(ports: list[int], want: bool, timeout: float = 8.0) -> list[int]:
    """up/down 的完成判据一律按端口：pid 文件只用于展示，过期不会误判成败。"""
    until = time.time() + timeout
    while True:
        got = [p for p in ports if port_open(p) is want]
        if len(got) == len(ports):
            return got
        if time.time() >= until:
            return got
        time.sleep(0.3)


def deploy_shim(dry: bool) -> int:
    """把 runtime/shim.py 装进受管 python.exe（shebang + 全文），先留一份可回退的备份。"""
    assert_no_running("部署 shim")
    exe = sorted(glob.glob(MANAGED_EXE))
    if not exe:
        raise Refused(f"受管 runtime 不在（{MANAGED_EXE}）→ 没有可部署目标；"
                      "从补丁副本启动一次 LibTV，主进程会重建 local-h3/")
    if len(exe) > 1:
        raise Refused("受管 runtime 有多个实例目录，部署目标有歧义：" + "、".join(exe)
                      + "\n  只该有一个 h3-managed-v1-*；另一个说明升级没清干净，先手工确认")
    target = exe[0]
    body = open(SHIM_SRC, "rb").read()
    if not body.endswith(b"\n"):
        body += b"\n"
    cur = open(target, "rb").read() if os.path.isfile(target) else b""
    if hashlib.sha256(cur.split(b"\n", 1)[1] if cur.startswith(b"#!") else cur).hexdigest() \
            == hashlib.sha256(body).hexdigest():
        print(f"受管 shim 已是工作区版本（{os.path.basename(os.path.dirname(os.path.dirname(target)))}）")
        return _reload_shim(dry)
    bak = os.path.join(ROOT, "build", "python.exe.prev-" + time.strftime("%H%M%S"))
    note(f"cp {target} {bak}", "留旧部署体，改坏了可回退（不进仓库）", dry)
    note(f"#!/usr/bin/python3 + runtime/shim.py 全文 → {target}",
         "部署形态必须是 shebang + 全文，verify_patch 按去 shebang 后的 sha 比对", dry)
    if not dry:
        shutil.copy2(target, bak)
        print(f"  旧部署体 → {bak}")
        with open(target, "wb") as fh:
            fh.write(b"#!/usr/bin/python3\n" + body)
    return _reload_shim(dry)


def _reload_shim(dry: bool) -> int:
    """重载开关只有一个：pkill 让主进程 generation++ 重新 spawn（0 running 已在调用前判过）。"""
    pids = managed_pids()
    if pids:
        note("pkill -f 'python_embeded/python.exe'",
             "只有主进程会重新 spawn（generation++）；手工 spawn 会与受管实例抢同一个 local-h3", dry)
        if not dry:
            subprocess.run(["pkill", "-f", "python_embeded/python.exe"])
            print("已重载：下一次生成会 spawn 新 shim（事件流里 generation 递增）")
    else:
        print("没有在跑的 shim，无需 pkill（新 shim 在主进程下次 spawn 时生效）")
    if not dry:
        subprocess.run(f"{sys.executable} {VP} | grep 受管", shell=True)
    return 0


def note(cmd: str, why: str, dry: bool) -> None:
    print(("[dry-run] " if dry else "") + cmd)
    print(f"     ↳ {why}")


def spawn_detached(argv: list, out: str, pidfile: str) -> str:
    """生成「能活过本次 shell 调用」的常驻启动命令（proxy 必须常驻，是我方唯一长期持有的进程）。

    ``nohup … &`` 不够：nohup 只挡 SIGHUP，进程仍在调用方的进程组里 ——
    AI 的 Shell 工具一收尾就整组被杀，症状是「当场端口在听、几分钟后 8188/8189/8190 全空」。
    先用极小的中间进程 ``os.setsid()`` 开新会话再 fork，中间进程随即退出，
    proxy 被 launchd 收养、自成一个会话/进程组，杀不到。
    """
    body = ("import os,subprocess;"
            "os.setsid();"
            f"c=subprocess.Popen({argv!r},stdin=subprocess.DEVNULL,"
            f"stdout=open({out!r},'ab'),stderr=subprocess.STDOUT);"
            f"open({pidfile!r},'w').write(str(c.pid)+chr(10))")
    return f"{shlex.quote(sys.executable)} -c {shlex.quote(body)}"


def run_plan(plan: list[dict], dry: bool, as_json: bool = False, out=None) -> int:
    """--dry-run 打印的就是要执行的同一条 shell 行，所以「看了 dry-run 就懂它会干什么」是成立的。
    写操作的 --json 只输出计划（等同 dry-run）：让 TUI 先看命令，执行仍需显式不带 --json。
    out 非 None = 把子进程输出并进那个文件句柄（TUI 里跑必须这么做，否则 launchctl 的几行会把画面搅花）。"""
    if as_json:
        print(json.dumps({"dry_run": True, "steps": plan}, indent=2, ensure_ascii=False))
        return 0
    for s in plan:
        note(s["cmd"], s["why"], dry)
    if dry:
        return 0
    for s in plan:
        sys.stdout.flush()          # 让「执行中的子进程输出」按真实顺序落在计划之后
        rc = subprocess.run(s["cmd"], shell=True, stdout=out, stderr=out).returncode
        if rc:
            print(f"❌ 中止：{s['cmd']}（exit {rc}）", file=sys.stderr)
            return rc
    return 0


def do_build(args) -> int:
    env = []
    if args.orig:
        orig = os.path.abspath(os.path.expanduser(args.orig))
        if not os.path.isfile(orig):
            raise Refused(f"--orig 不是文件：{orig}")
        env.append(f"LIBTV_ORIG={shlex.quote(orig)}")
    if args.seed_from:
        if not args.seed:
            raise Refused("--seed-from 必须与 --seed 同用")
        seed_from = os.path.abspath(os.path.expanduser(args.seed_from))
        if not os.path.isdir(seed_from):
            raise Refused(f"--seed-from 不是 app bundle：{seed_from}")
        env.append(f"LIBTV_SEED_BUNDLE={shlex.quote(seed_from)}")
    env_prefix = " ".join(env) + (" " if env else "")

    v1, v2 = sha(VENDOR_ASAR), sha(VENDOR_ASAR2)
    if not args.orig and v1 and v2 and v1 != v2:
        print(f"ℹ️ vendor 基线 …{v1[:8]}（{_baseline_version()}）≠ 已安装原版 …{v2[:8]}（{_installed_app_version()}）："
              "vendor 钉在已验证 known-good；若确需跟随更新通道，先 verify_patch 判锚点再刷新")
    b = bundle_at(args.bundle) if args.bundle else None
    if args.bundle and b is None:
        raise Refused(f"--bundle {args.bundle} 不是 /tmp 下的 LibTV-*.app 副本"
                      "（/Applications 的原版和仓库产物都不能当运行副本）")
    if args.deploy and b is None:
        b = active_bundle()
    if args.deploy:
        # 闸必须盖在「真正会被覆盖的那个副本」上 → 显式把运行副本传给 build.sh，不靠它的默认值
        if b is None:
            if not args.seed:
                raise Refused("/tmp 下没有运行副本（会被系统清理）→ --deploy 要配 --seed，"
                              "从 /Applications 复制一份再打补丁")
            line = f"{env_prefix}{BUILD_SH} --deploy --seed-bundle"
            print("运行副本：新建 /tmp/LibTV-P.app（build.sh 的默认 LIBTV_RUN_BUNDLE）")
        else:
            gate_deploy("--deploy 覆盖运行副本", b)
            line = (f"LIBTV_RUN_BUNDLE={shlex.quote(b['path'])} {env_prefix}{BUILD_SH} --deploy"
                    + (" --seed-bundle" if args.seed else ""))
            print(f"运行副本：{b['path']}")
    else:
        line = env_prefix + BUILD_SH
        if args.bundle:
            print("ℹ️  --bundle 只在 --deploy 时有意义（build.sh 用它挑运行副本）")
    plan = [{"cmd": line,
             "why": "extract → patch → pack → 锚点复检 → 4 个测试（任一失败即停）"}]
    rc = run_plan(plan, args.dry_run or args.json, args.json)
    if rc or args.dry_run or args.json:
        return rc

    a = sha(BUILD_ASAR)
    live = active_bundle()
    blob = (anchors_report([BUILD_ASAR]).get("targets") or {}).get(BUILD_ASAR) or {}
    bad = [k for k, v in (blob.get("anchors") or {}).items()
           if not k.startswith("受管 python.exe") and v not in ("PATCHED", "OK")]
    print(f"复检：产物 …{(a or '缺')[:8]} " + ("锚点全部 PATCHED" if not bad else f"❌ 漂移 {bad}"))
    if bad:
        return 1
    if not args.deploy:
        cur = live["sha"] if live else None
        if a != cur:
            print(f"⚠️ 产物 ≠ 正在跑的副本（运行 …{cur[:8] if cur else '无副本'}）：新补丁没生效。"
                  "确认 0 running 后 python3 ctl.py build --deploy"
                  "（副本里的一次性 [H3DBG] 探针会被一并冲掉）")
    if args.no_shim:
        print("--no-shim：跳过受管 shim 部署（ctl doctor 会报 受管 shim DRIFT）")
    else:
        deploy_shim(False)
    return 0


# ───────────────────────── MiniMax Design L1（18188 伪装后端）

def design_paths(args) -> tuple[str, str]:
    data_dir = os.path.abspath(os.path.expanduser(args.data_dir))
    install_dir = design_proxy.resolve_install_root(data_dir, args.install_dir)
    return data_dir, install_dir


def design_proxy_pid_targets() -> list:
    """进程判据只认这两份：仓库副本（手工 design-up）与状态根下的 service/ 副本（LaunchAgent）。"""
    return [DESIGN_PROXY_SRC, os.path.join(DESIGN_SERVICE_DIR, "design_proxy.py")]


def design_proxy_pids() -> list:
    # 只认一份的话 design-down 就不知道该让位，18188 会被两边抢
    return script_pids(design_proxy_pid_targets())


def design_stats(port: int) -> dict | None:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/system_stats", timeout=2) as response:
            return json.loads(response.read())
    except Exception:                                          # noqa: BLE001
        return None


def design_base(stats: dict | None) -> str | None:
    argv = ((stats or {}).get("system") or {}).get("argv") or []
    if "--base-directory" not in argv:
        return None
    try:
        return os.path.abspath(argv[argv.index("--base-directory") + 1])
    except (IndexError, ValueError):
        return None


def design_summary() -> dict:
    """TUI 摘要：响应/归属以 18188 实际状态为准，亲和只展示路由文件里的持久化计数。"""
    data_dir = os.path.abspath(os.path.expanduser(design_proxy.DEFAULT_DATA_DIR))
    try:
        state = design_proxy.read_json(os.path.join(data_dir, "backend-state.json"))
    except (OSError, ValueError):
        state = {}
    routes_path = os.path.join(data_dir, "router-routes.json")
    try:
        routes = design_proxy.read_json(routes_path)
    except (OSError, ValueError):
        routes = {}
    port = design_proxy.DEFAULT_PORT
    pids = design_proxy_pids()
    stats = design_stats(port) if port_open(port) else None
    upstreams = routes.get("upstreams") or [f"{h}:{p}" for h, p in upstream_cluster()]
    last_idx = routes.get("last")
    last_upstream = (upstreams[last_idx]
                     if isinstance(last_idx, int) and 0 <= last_idx < len(upstreams) else None)
    files = routes.get("files")
    return {"port": port, "pids": pids, "responding": stats is not None,
            "base": design_base(stats), "pid": pids[0] if pids else None,
            # backend-state.json 只在反代**启动时**写自己 pid：它和现役 pids 不一致就说明这文件过期了
            "stateStale": bool(state.get("pid"))
                          and (not pids or f"{state.get('pid')}" not in {str(p) for p in pids}),
            "managedBy": state.get("managedBy"),
            "managed": state.get("managedBy") == design_proxy.MARKER,
            "dataDir": data_dir, "version": state.get("version"),
            "buildId": state.get("buildId"), "installDir": state.get("installDir"),
            "routes": {"path": routes_path, "exists": os.path.isfile(routes_path),
                       "clients": len(routes.get("clients") or {}),
                       "prompts": len(routes.get("prompts") or {}),
                       "files": len(files) if isinstance(files, list) else 0,
                       "names": len(routes.get("names") or {}),
                       "last": last_upstream, "savedAt": routes.get("savedAt")},
            "service": design_service_info(),
            "bundle": design_bundle_state(data_dir)}


# Design 线要常驻就同样撞 TCC：launchd 起的后台进程没有「文稿文件夹」授权，直接指仓库里的
# runtime/design_proxy.py 会 `can't open file …: Operation not permitted`，KeepAlive 于是
# 变成每 15 s 一次的失败重试 → 服务跑状态根下的 service/ 副本（design_proxy 会 import shim）。
DESIGN_SERVICE_LABEL = "com.libtv.design-proxy"
DESIGN_SERVICE_PLIST = os.path.join(LAUNCH_AGENTS, DESIGN_SERVICE_LABEL + ".plist")
DESIGN_DATA_DIR = os.path.abspath(os.path.expanduser(design_proxy.DEFAULT_DATA_DIR))
DESIGN_SERVICE_DIR = os.path.join(DESIGN_DATA_DIR, "service")
DESIGN_SERVICE_FILES = {"design_proxy.py": DESIGN_PROXY_SRC, "shim.py": SHIM_SRC}
# 就绪等待：plist 的 KeepAlive 退避是 15 s，bootout 刚杀的旧进程还可能占着端口，
# 所以 bootstrap 之后要跨过至少一个退避周期（详见 design_service_ready_check）。
DESIGN_KICK_AFTER = 15.0
DESIGN_READY_TIMEOUT = 45.0


def design_service_drift() -> list:
    return files_drift(DESIGN_SERVICE_DIR, DESIGN_SERVICE_FILES)


def deploy_design_service_files() -> list:
    return deploy_files(DESIGN_SERVICE_DIR, DESIGN_SERVICE_FILES)


def design_bundle_state(data_dir: str = "", plugin_dir: str = "", target: str = "") -> dict:
    """app 里 `hub/backend-bundle.json` 的 (version, target, buildId) 对比状态根
    `backend/current.json` 的三元组 —— 判据必须和 `design_proxy.prepare_state()` 的拒绝闸一致：
    那边比的是 manifest 的 **target 键**，不是 bundle 内层的 target 字段。

    升级 Design 客户端后这一发最先撞：不比对就会把「伪装后端还在 18188 应答」当成健康，
    而安装态其实还钉在旧 bundle 上，`design-up` 会直接拒绝接管。"""
    data_dir = os.path.abspath(os.path.expanduser(data_dir or DESIGN_DATA_DIR))
    plugin_dir = plugin_dir or design_proxy.DEFAULT_PLUGIN_DIR
    target = target or design_proxy.default_target()
    out = {"target": target, "bundle": None, "current": None, "managedBy": "", "drift": False, "note": ""}
    try:
        b = design_proxy.bundle_identity(plugin_dir, target)
        out["bundle"] = (str(b["version"]), target, str(b["buildId"]))
    except Exception as exc:                       # 客户端没装 / 换了路径 / manifest 形状变了
        out["note"] = f"读不到 bundle（{plugin_dir}）：{exc}"
        return out
    cur_path = os.path.join(data_dir, "backend", "current.json")
    if not os.path.isfile(cur_path):
        out["note"] = "状态根还没有安装态，design-up 会按当前 bundle 预置"
        return out
    try:
        with open(cur_path, encoding="utf-8") as fh:
            cur = json.load(fh)
    except Exception as exc:
        out["note"] = f"读不到 {cur_path}：{exc}"
        return out
    out["current"] = (str(cur.get("version")), str(cur.get("target", "legacy")),
                      str(cur.get("buildId", "legacy")))
    out["managedBy"] = str(cur.get("managedBy") or "")
    if out["current"] != out["bundle"]:
        out["drift"] = True
        out["note"] = (f"bundle={out['bundle']} ≠ 安装态={out['current']} —— 客户端升级过；"
                       "design-down --purge-state（只删我方预置）后 design-up 重新预置，"
                       "再 design-models status-all 看 28 个 pin 漂没漂")
    return out


def design_service_plist() -> dict:
    return {
        "Label": DESIGN_SERVICE_LABEL,
        # 不钉 --data-dir/--install-dir：安装根由 HUB_PLUGIN_DATA_DIR + 官方 bundle 发现在运行时
        # 解析，钉死等于把「Design 换版本」变成改 plist
        "ProgramArguments": [sys.executable,
                             os.path.join(DESIGN_SERVICE_DIR, "design_proxy.py"), "serve"],
        "RunAtLoad": True,
        "KeepAlive": True,                    # 崩了/被杀都要拉回来（ThrottleInterval 防打转）
        "ThrottleInterval": 15,
        "WorkingDirectory": DESIGN_SERVICE_DIR,
        "StandardOutPath": os.path.join(DESIGN_DATA_DIR, "design-proxy.out.log"),
        "StandardErrorPath": os.path.join(DESIGN_DATA_DIR, "design-proxy.err.log"),
        # launchd 环境里没有我们的 shell 变量：状态根不钉死就会漂到别的 data-dir
        "EnvironmentVariables": {"HUB_PLUGIN_DATA_DIR": DESIGN_DATA_DIR},
    }


def _etime_secs(text: str) -> int | None:
    """`ps -o etime=` 的 [[dd-]hh:]mm:ss → 秒。macOS 的 ps 没有 etimes，只能这样解析。"""
    s = (text or "").strip()
    if not s:
        return None
    days = 0
    if "-" in s:
        d, s = s.split("-", 1)
        if not d.isdigit():
            return None
        days = int(d)
    parts = s.split(":")
    if not 1 <= len(parts) <= 3 or not all(p.isdigit() for p in parts):
        return None
    hh, mm, ss = ([0] * (3 - len(parts))) + [int(p) for p in parts]
    return ((days * 24 + hh) * 60 + mm) * 60 + ss


def _proc_elapsed(pid: int) -> int | None:
    try:
        raw = subprocess.run(["ps", "-o", "etime=", "-p", str(pid)],
                             capture_output=True, text=True, timeout=5).stdout
    except Exception:
        return None
    return _etime_secs(raw)


def design_runtime_staleness(pids: list[int] | None = None, now: float | None = None) -> list[str]:
    """「副本已同步、进程没重载」：sha 比对是绿的，launchd 却一路跑旧代码。
    判据只有一个 —— **状态根副本**的 mtime 晚于进程起始时刻（留 2 s 容差，
    design-install-service 是先拷后 bootstrap，正常顺序下副本必然更旧）。
    注意别拿工作区源文件比：工作区改了但没部署是 drift 那条的判据，重复报成 running-stale 只会误导。"""
    newest = max((os.path.getmtime(os.path.join(DESIGN_SERVICE_DIR, name))
                  for name in DESIGN_SERVICE_FILES
                  if os.path.isfile(os.path.join(DESIGN_SERVICE_DIR, name))), default=0.0)
    if newest <= 0:
        return []
    now = now if now is not None else time.time()
    out = []
    for pid in (pids if pids is not None else design_proxy_pids()):
        el = _proc_elapsed(pid)
        if el is not None and newest > now - el + 2.0:
            out.append(f"pid {pid} 起于 {el} s 前，副本改于更晚（重载未做）")
    return out


def design_service_info() -> dict:
    inst = os.path.isfile(DESIGN_SERVICE_PLIST)
    if not inst:
        return {"installed": False, "loaded": False, "dir": DESIGN_SERVICE_DIR, "drift": [],
                "note": "未安装（第三条线靠手工 ctl design-up，重启机器后不会自启）"}
    loaded, note = launchd_loaded(DESIGN_SERVICE_LABEL)
    return {"installed": True, "loaded": loaded, "dir": DESIGN_SERVICE_DIR,
            "drift": design_service_drift() if loaded or inst else [],
            "runtime_stale": design_runtime_staleness() if loaded else [],
            "note": f"已加载 {note}" if loaded else f"plist 在但没加载：{note}"}


def _wait_for(pred, timeout: float, interval: float = 0.2) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if pred():
            return True
        time.sleep(interval)
    return bool(pred())


def design_wait_unloaded(timeout: float = 8.0) -> bool:
    """`launchctl bootout` 是异步的：命令返回后旧 job 可能还在退场。这个窗口里 bootstrap
    会被随后完成的移除一起带走 —— 实测 bootstrap 回 0、新进程从未起过、job 也不在 launchd 里，
    15 s 后只能判「不是慢，是没起来」。所以装载前先等它真的消失。"""
    return _wait_for(lambda: not launchd_loaded(DESIGN_SERVICE_LABEL)[0], timeout)


def design_bootstrap_verified(attempts: int = 3, settle: float = 1.0) -> tuple[int, str]:
    """bootstrap 之后再确认 job 真进了 launchd；若被迟到的移除带走，重装一次。"""
    bad: tuple[int, str] = (0, "")
    for _ in range(attempts):
        bad = launchd_bootstrap(DESIGN_SERVICE_PLIST)
        if bad[0]:
            return bad
        if _wait_for(lambda: launchd_loaded(DESIGN_SERVICE_LABEL)[0], settle, 0.1):
            return bad
    return 1, (f"bootstrap 回 0 但 job 反复从 launchd 消失（已重试 {attempts} 次）"
               + (f"：{bad[1]}" if bad[1] else "：看 launchctl print 与 design-proxy.err.log"))


def do_design_install_service(args) -> int:
    for name, src in DESIGN_SERVICE_FILES.items():
        if not os.path.isfile(src):
            raise Refused(f"缺 {src}")
    info = design_service_info()
    if info["loaded"] and not args.force:
        print(f"✅ 服务已在跑：{DESIGN_SERVICE_LABEL}（{info['note']}）—— 要换 plist 先 uninstall-service 再装")
        return 0
    # 手工起的 design_proxy 占着 18188：不让位，服务 bind 不上会被 KeepAlive 反复重启
    pids = design_proxy_pids()
    plan: list = []
    if pids:
        assert_no_running("把手工起的 design_proxy 换成 LaunchAgent")
        step(plan, ["kill", *map(str, pids)],
             "先让位：手工进程占着 127.0.0.1:18188，服务绑不上端口会被 KeepAlive 每 15 s 重试")
        step(plan, ["rm", "-f", os.path.join(PIDS_DIR, "design-proxy.pid")],
             "清掉手工记账的 pid 文件，此后 18188 的归属由 launchd 说")
    if info["loaded"]:
        step(plan, ["launchctl", "bootout", f"{service_domain()}/{DESIGN_SERVICE_LABEL}"],
             "已加载先摘掉 —— plist 改了必须重新 bootstrap 才生效")
    body = plistlib.dumps(design_service_plist(), fmt=plistlib.FMT_XML).decode()
    launch = ["launchctl", "bootstrap", service_domain(), DESIGN_SERVICE_PLIST]
    extras = [(f"sync {', '.join(sorted(DESIGN_SERVICE_FILES))} → {DESIGN_SERVICE_DIR}",
               "launchd 起的进程没有 ~/Documents 的 TCC 授权，所以服务跑状态根下的副本；"
               "design_proxy.py 会 import shim，两个一起放"),
              (f"write {DESIGN_SERVICE_PLIST}",
               f"0644，{len(body)} B：RunAtLoad + KeepAlive(15s) + HUB_PLUGIN_DATA_DIR 钉死"),
              (" ".join(launch), "装载并立刻起跑")]
    if args.dry_run or args.json:
        for cmd, why in extras:
            plan.append({"cmd": cmd, "why": why})
        return run_plan(plan, True, args.json)
    rc = run_plan(plan, False)
    if rc:
        print(f"❌ 前置清理失败（exit {rc}），未改写 plist", file=sys.stderr)
        return rc
    for cmd, why in extras[:2]:
        print(f"[→] {cmd}")
        print(f"     ↳ {why}")
    deploy_design_service_files()
    os.makedirs(LAUNCH_AGENTS, exist_ok=True)
    os.makedirs(DESIGN_DATA_DIR, exist_ok=True)
    with open(DESIGN_SERVICE_PLIST, "w", encoding="utf-8") as fh:
        fh.write(body)
    os.chmod(DESIGN_SERVICE_PLIST, 0o644)
    print(f"[→] {extras[2][0]}")
    # 旧 job/手工进程刚被摘掉，等它真退场再装载，否则新 job 会被迟到的移除带走
    design_wait_unloaded()
    bad = design_bootstrap_verified()
    if bad[0]:
        print(f"❌ 装载失败：{bad[1]}\n"
              f"   plist 留在 {DESIGN_SERVICE_PLIST}，可 design-uninstall-service 清掉"
              f"或手工 python3 ctl.py design-up 先用着", file=sys.stderr)
        return 1
    data_dir, install_dir = design_paths(args)
    rc = design_service_ready_check(args.port, data_dir, os.path.join(install_dir, "userdata"))
    info2 = design_service_info()
    if rc == 0:
        print(f"✅ {DESIGN_SERVICE_LABEL} {info2['note']}；跑 {DESIGN_SERVICE_DIR}")
        print(f"   plist: {DESIGN_SERVICE_PLIST}")
        print(f"   改 runtime/design_proxy.py 后要 design-install-service --force 刷新副本"
              f"（不一致时 doctor 会 WARN）")
        print("   想验常驻：kill 掉那个 pid，15 s 内 launchd 会重新拉起")
    else:
        print(f"⚠️ 服务态：{info2['note']}；18188 未就绪 —— 看 "
              f"{os.path.join(DESIGN_DATA_DIR, 'design-proxy.err.log')} 与 "
              f"`launchctl print {service_domain()}/{DESIGN_SERVICE_LABEL}`；"
              f"急着用可以 design-uninstall-service 后 design-up", file=sys.stderr)
    return rc


def do_design_uninstall_service(args) -> int:
    info = design_service_info()
    if not info["installed"]:
        print("没装过 Design 服务（plist 不在），无需卸载")
        return 0
    plan: list = []
    if info["loaded"]:
        step(plan, ["launchctl", "bootout", f"{service_domain()}/{DESIGN_SERVICE_LABEL}"],
             "停 job 并从 launchd 摘掉 —— 会顺带杀掉 design_proxy，18188 随之释放")
    step(plan, ["rm", "-f", DESIGN_SERVICE_PLIST],
         "只删 plist；service/ 副本与 design-proxy.jsonl 是历史与在跑形态，不删")
    rc = run_plan(plan, args.dry_run or args.json, args.json)
    if rc or args.dry_run or args.json:
        return rc
    info2 = design_service_info()
    if info2["installed"] or info2["loaded"]:
        print(f"❌ 仍在：{info2['note']}", file=sys.stderr)
        return 1
    still = port_open(args.port)
    print(f"✅ 已卸载（{info['note']}）"
          + (f"；⚠️ 18188 仍在听（pid {design_proxy_pids()} 不是我方的 LaunchAgent job？）" if still
             else "；第三条线要再用得手工 python3 ctl.py design-up"))
    return 0


def design_command(args, command: str, data_dir: str, install_dir: str) -> str:
    argv = [sys.executable, design_proxy.__file__, command,
            "--data-dir", data_dir, "--install-dir", install_dir,
            "--plugin-dir", args.plugin_dir]
    if args.bundle_target:
        argv += ["--bundle-target", args.bundle_target]
    if command == "serve":
        argv += ["--port", str(args.port)]
        for upstream in args.upstream or []:
            argv += ["--upstream", upstream]
    return shlex.join(argv)


def design_ready_check(port: int, data_dir: str, userdata: str) -> int:
    """端口 + argv 改写双判；手工起的和 LaunchAgent 起的都走这一段，判据别写两份。"""
    if wait_ports([port], True, timeout=15) != [port]:
        print(f"❌ {port} 未就绪，详见 {os.path.join(data_dir, 'design-proxy.out.log')}", file=sys.stderr)
        return 1
    return design_argv_check(port, data_dir, userdata)


def design_argv_check(port: int, data_dir: str, userdata: str, timeout: float = 15) -> int:
    """端口开了之后那半：/system_stats 必须是我方反代、且 base-directory 已按 argv 改写。"""
    deadline = time.monotonic() + timeout
    stats = None
    while True:
        stats = design_stats(port)
        if design_base(stats) == os.path.abspath(userdata):
            break
        if time.monotonic() >= deadline:
            print(f"❌ 端口已开但 /system_stats 不可用或 argv 未改写，详见 "
                  f"{os.path.join(data_dir, 'design-proxy.out.log')} / design-proxy.jsonl",
                  file=sys.stderr)
            return 1
        time.sleep(0.5)
    print(f"✅ Design 伪装后端已监听 127.0.0.1:{port}；事件流 "
          f"{os.path.join(data_dir, 'design-proxy.jsonl')}")
    print(f"   base-directory = {design_base(stats)}")
    return 0


def design_service_ready_check(port: int, data_dir: str, userdata: str,
                               timeout: float | None = None,
                               kick_after: float | None = None,
                               _now=time.monotonic, _sleep=time.sleep) -> int:
    """bootstrap 之后的等待：不能沿用「自己 spawn、15 s 必开」的判据。

    plist 的 KeepAlive 退避正好是 15 s，而 bootout 刚杀掉的旧进程可能还没释放端口，
    新进程第一次 bind 会失败 —— launchd 在退避窗口里不会自己再试。单次 15 s 探测因此
    会把「马上就来」判成失败（真实发生过：install-service --force exit 1，服务随后起来）。
    这里等到 45 s（覆盖两个退避周期），并在 kick_after 秒仍无端口时补一次
    `kickstart -k`；但如果那时 job 已经不在 launchd 里，那就是没起来，立刻失败别干等。
    """
    timeout = DESIGN_READY_TIMEOUT if timeout is None else timeout
    kick_after = DESIGN_KICK_AFTER if kick_after is None else kick_after
    start = _now()
    kicked = False
    while True:
        if port_open(port):
            return design_argv_check(port, data_dir, userdata)
        elapsed = _now() - start
        if not kicked and elapsed >= kick_after:
            loaded, note = launchd_loaded(DESIGN_SERVICE_LABEL)
            if not loaded:
                print(f"❌ {DESIGN_SERVICE_LABEL} 已不在 launchd 里（{note}）："
                      f"不是慢，是没起来 —— 看 `launchctl print "
                      f"{service_domain()}/{DESIGN_SERVICE_LABEL}` 与 "
                      f"{os.path.join(data_dir, 'design-proxy.err.log')}", file=sys.stderr)
                return 1
            launchd_kickstart(DESIGN_SERVICE_LABEL)
            kicked = True
        elif elapsed >= timeout:
            print(f"❌ {port} 在 {elapsed:.0f}s 内没开（{DESIGN_SERVICE_LABEL} "
                  f"{launchd_loaded(DESIGN_SERVICE_LABEL)[1]}）；详见 "
                  f"{os.path.join(data_dir, 'design-proxy.out.log')}", file=sys.stderr)
            return 1
        _sleep(0.5)


def do_design_up(args) -> int:
    data_dir, install_dir = design_paths(args)
    userdata = os.path.join(install_dir, "userdata")
    if not args.prepare_only:
        # 常驻形态优先：LaunchAgent 已加载时绝不再起一个手工进程去抢 18188
        info = design_service_info()
        if info["loaded"]:
            if port_open(args.port) and design_base(design_stats(args.port)) == os.path.abspath(userdata):
                print(f"✅ 127.0.0.1:{args.port} 由 LaunchAgent 常驻"
                      f"（{DESIGN_SERVICE_LABEL} · {info['note']} · 跑 {info['dir']}）")
                if info["drift"]:
                    print(f"⚠️ 常驻 design 副本过期/缺失 {info['drift']}"
                          " → python3 ctl.py design-install-service --force")
                return 0
            plan = [{"cmd": f"launchctl kickstart -k {service_domain()}/{DESIGN_SERVICE_LABEL}",
                     "why": "服务已加载但 18188 不在听：重拉这一个 job"
                            "（KeepAlive 在退避窗口里不会自己动），别再起一个手工进程抢端口"}]
            rc = run_plan(plan, args.dry_run or args.json, args.json)
            if rc or args.dry_run or args.json:
                return rc
            launchd_kickstart(DESIGN_SERVICE_LABEL)
            return design_ready_check(args.port, data_dir, userdata)
    if not args.prepare_only and port_open(args.port):
        stats = design_stats(args.port)
        base = design_base(stats)
        if base == userdata and design_proxy_pids():
            print(f"Design 伪装后端已在 127.0.0.1:{args.port}，userdata={userdata}")
            return 0
        raise Refused(f"127.0.0.1:{args.port} 已被其他后端占用（base-directory={base}）；"
                      "先退出或停止它，拒绝接管真实 ComfyUI")
    if design_proxy_pids() and not port_open(args.port):
        raise Refused("已有 design_proxy.py 进程但端口未就绪；先查 "
                      f"{os.path.join(data_dir, 'design-proxy.out.log')}，不要重复启动")

    if args.prepare_only:
        plan = [{"cmd": design_command(args, "prepare-state", data_dir, install_dir),
                 "why": "只预置 current.json/.ready/userdata，不启动 18188；不覆盖真实安装"}]
    else:
        out = os.path.join(data_dir, "design-proxy.out.log")
        pidfile = os.path.join(PIDS_DIR, "design-proxy.pid")
        argv = shlex.split(design_command(args, "serve", data_dir, install_dir))
        command = spawn_detached(argv, out, pidfile)
        plan = [{"cmd": f"mkdir -p {shlex.quote(data_dir)} {shlex.quote(PIDS_DIR)}; {command}",
                 "why": "先预置安装态，再以独立会话常驻 18188 HTTP/WS 反代；pid 文件只用于记账"}]
    rc = run_plan(plan, args.dry_run or args.json, args.json)
    if rc or args.dry_run or args.json or args.prepare_only:
        return rc
    return design_ready_check(args.port, data_dir, userdata)


def do_design_down(args) -> int:
    data_dir, install_dir = design_paths(args)
    info = design_service_info()
    pids = design_proxy_pids()
    plan: list[dict] = []
    if info["loaded"]:
        step(plan, ["launchctl", "bootout", f"{service_domain()}/{DESIGN_SERVICE_LABEL}"],
             "服务在跑就先摘 job —— 只 kill 会被 KeepAlive 15 s 内拉回，18188 又亮起来")
    elif pids:
        step(plan, ["kill", *map(str, pids)], "只停 design_proxy.py，不碰真实 ComfyUI")
        step(plan, ["rm", "-f", os.path.join(PIDS_DIR, "design-proxy.pid")], "清理记账 pid 文件")
    else:
        print("没有在跑的 design_proxy.py；18188 上的其他进程不会被停止")
    command = "purge-state" if args.purge_state else "restore-state"
    why = ("恢复/删除 backend-state.json，并只删除本实现创建的 current.json/.ready"
           if args.purge_state else "恢复启动前的 backend-state.json；保留伪装安装态以便下次启动")
    step(plan, [design_command(args, command, data_dir, install_dir)], why)
    return run_plan(plan, args.dry_run or args.json, args.json)


def do_design_status(args) -> int:
    data_dir, install_dir = design_paths(args)
    state_path = os.path.join(data_dir, "backend-state.json")
    current_path = os.path.join(install_dir, "backend", "current.json")
    try:
        state = design_proxy.read_json(state_path)
    except (OSError, ValueError):
        state = {}
    try:
        current = design_proxy.read_json(current_path)
    except (OSError, ValueError):
        current = {}
    stats = design_stats(args.port)
    argv = ((stats or {}).get("system") or {}).get("argv") or []
    pids = design_proxy_pids()
    state_pid = state.get("pid")
    # backend-state.json 是**进程启动时**自己写的，所以它只证明「那一刻谁在跑」：
    # 反代被 kill 却没走到 restore，或 prepare-state 先写过，文件就会留着上个 pid。
    # 现役判定永远以 pids 为准，这行只是记录值。
    state_stale = bool(state_pid) and (not pids or f"{state_pid}" not in {str(p) for p in pids})
    result = {
        "pids": pids, "port": args.port, "responding": stats is not None,
        "argv": argv, "dataDir": data_dir, "installDir": install_dir,
        "current": current, "backendState": state, "stateStale": state_stale,
        "managedByProxy": state.get("managedBy") == design_proxy.MARKER,
        "service": design_service_info(),
        "bundle": design_bundle_state(data_dir, getattr(args, "plugin_dir", "")),
    }
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    print(f"design_proxy pids: {result['pids'] or '无'}")
    print(f"18188 responding: {result['responding']}")
    svc = result["service"]
    print(f"LaunchAgent({DESIGN_SERVICE_LABEL}): {svc['note']}"
          + (f"；⚠️ 副本漂移 {svc['drift']} → python3 ctl.py design-install-service --force"
             if svc["drift"] else ""))
    print(f"installDir: {install_dir}")
    print(f"current: {current.get('version') or '缺失'} / {current.get('buildId') or '-'}"
          f" / managedBy={current.get('managedBy') or 'real-or-unknown'}")
    bund = result["bundle"]
    if bund["drift"] or bund["bundle"] is None:
        print(f"⚠️ app bundle ↔ 安装态: {bund['note']}")
    if result["stateStale"]:
        # 过期的记录值不能当 pid 打出来：现役以 pids 为准，文件里那个只在括号里交代来历
        print(f"backend-state: 现役 pid={','.join(str(p) for p in pids) or '无'}"
              f"（文件记录 {state_pid} 已过期；反代启动时才重写）"
              f" port={state.get('port')} managedBy={state.get('managedBy') or 'real-or-unknown'}")
    else:
        print(f"backend-state: pid={state_pid} port={state.get('port')}"
              f" managedBy={state.get('managedBy') or 'real-or-unknown'}")
    if argv:
        print(f"system.argv: {argv}")
    return 0


def do_design_models(args) -> int:
    data_dir = os.path.abspath(os.path.expanduser(args.data_dir))
    if args.action == "status-all":
        catalog = None
        try:
            catalog = design_proxy.fetch_json(
                args.gateway.rstrip("/") + "/api/comfyui/featured-workflows?locale=zh")
        except design_proxy.DesignError as exc:
            catalog_error = str(exc)
        else:
            catalog_error = None
        result = {"variants": [], "catalogError": catalog_error}
        for workflow_id, variant in design_proxy.DESIGN_VARIANTS.items():
            item = design_proxy.h3_workflow_status(
                data_dir, workflow_id, variant["filename"], include_preflight=False)
            item["templateName"] = variant["templateName"]
            if catalog is not None:
                featured = next((entry for entry in catalog.get("workflows", [])
                                 if entry.get("id") == workflow_id), None)
                if featured is not None:
                    item["catalog"] = {key: featured.get(key) for key in (
                        "installed", "selectable", "readiness", "reason",
                        "dependencyAvailability")}
            result["variants"].append(item)
        result["preflight"] = design_proxy.h3_preflight_status(data_dir)
        if args.json:
            print(json.dumps(result, ensure_ascii=False, indent=2))
        else:
            print(f"Design models: {len(result['variants'])}")
            for item in result["variants"]:
                catalog_state = item.get("catalog") or {}
                print(f"  {item['templateName']}: mapped={item['mapped']} "
                      f"graphMatches={item['graphMatches']} "
                      f"selectable={catalog_state.get('selectable')} "
                      f"readiness={catalog_state.get('readiness')}")
                if catalog_state.get("reason"):
                    print(f"    reason: {catalog_state['reason']}")
            preflight = result["preflight"]
            missing = [entry for entry in preflight["files"] if entry["state"] == "missing"]
            print(f"Preflight configured={preflight.get('configured')} "
                  f"missing={len(missing)} root={preflight.get('root')}")
            if catalog_error:
                print(f"catalogError: {catalog_error}", file=sys.stderr)
        if any(item.get("installsError") or item.get("workflowError")
               for item in result["variants"]):
            return 1
        return 0

    if args.action in ("preflight-enable", "preflight-disable"):
        apply = not (args.dry_run or args.json)
        if args.action == "preflight-enable":
            result = design_proxy.enable_h3_preflight(data_dir, apply=apply)
        else:
            result = design_proxy.disable_h3_preflight(data_dir, apply=apply)
        result["dryRun"] = not apply
        if not apply or args.json or args.dry_run:
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 0
        print(("✅ 已创建/更新预检占位并加入模型搜索路径"
                if args.action == "preflight-enable" else "✅ 已移除自有预检占位和模型路径"))
        print(f"   root={result['root']}")
        if args.action == "preflight-enable":
            print("   这些文件不是真实权重；实际执行仍必须由远端提供对应模型。")
        else:
            print(f"   同名真实文件保留：{len(result['preexistingKept'])} 个")
        return 0

    apply = not (args.dry_run or args.json)
    if args.action == "enable-all":
        zh = (design_proxy.json_document(args.featured_zh) if args.featured_zh else
              design_proxy.fetch_json(
                  args.gateway.rstrip("/") + "/api/comfyui/featured-workflows?locale=zh"))
        en = (design_proxy.json_document(args.featured_en) if args.featured_en else
              design_proxy.fetch_json(
                  args.gateway.rstrip("/") + "/api/comfyui/featured-workflows?locale=en"))
        prepared = []
        for workflow_id, variant in design_proxy.DESIGN_VARIANTS.items():
            quoted = urllib.parse.quote(workflow_id, safe="")
            official = design_proxy.fetch_json(
                args.gateway.rstrip("/")
                + f"/api/comfyui/workflows/{quoted}?include_graph=true")
            plan = design_proxy.enable_h3_workflow(
                data_dir, workflow_id, official,
                design_proxy.featured_item(zh, workflow_id),
                design_proxy.featured_item(en, workflow_id), False,
                variant["officialSha256"], variant["sourceSha256"],
                variant["filename"], variant["rootWidgets"], variant["swapLoaders"])
            prepared.append((official, plan))
        if not apply:
            print(json.dumps({"dryRun": True, "results": [plan for _, plan in prepared]},
                             ensure_ascii=False, indent=2))
            return 0
        results = []
        for official, plan in prepared:
            variant = design_proxy.DESIGN_VARIANTS[plan["workflowId"]]
            result = design_proxy.enable_h3_workflow(
                data_dir, plan["workflowId"], official,
                design_proxy.featured_item(zh, plan["workflowId"]),
                design_proxy.featured_item(en, plan["workflowId"]), True,
                variant["officialSha256"], variant["sourceSha256"],
                variant["filename"], variant["rootWidgets"], variant["swapLoaders"])
            results.append(result)
            print(f"✅ {variant['templateName']}: {result['workflowPath']}")
        print(f"   已处理 {len(results)} 个变体；installs={results[0]['installsPath']}")
        print("   依赖是否就绪以 design-models status-all 的 catalog/dependencyAvailability 为准。")
        return 0

    if args.action == "disable-all":
        results = [design_proxy.disable_h3_workflow(
            data_dir, workflow_id, variant["filename"], False)
            for workflow_id, variant in design_proxy.DESIGN_VARIANTS.items()]
        if apply:
            results = [design_proxy.disable_h3_workflow(
                data_dir, workflow_id, variant["filename"], True)
                for workflow_id, variant in design_proxy.DESIGN_VARIANTS.items()]
        if not apply or args.json or args.dry_run:
            print(json.dumps({"dryRun": not apply, "results": results},
                             ensure_ascii=False, indent=2))
            return 0
        removed = sum(bool(item["removed"]) for item in results)
        print(f"✅ 已移除 {removed} 个官方 template 映射；工作流 JSON 均保留")
        return 0


# ── 偏好链路档案与双链路自动回退（同一批 4090 的两条物理链路）-------------------
# 10.203.3.52 / 121.17.49.99 是同一批实例的两条物理入口，业务上不区分（DESIGN §8.3）。
# 运行期由 shim.resolve_cluster() 按实例可达性自动选路；改偏好则写 upstream-profile.json
# 并重启三条线，有 running 一律拒绝（与「不 pkill shim / 不 --deploy」同一条硬规则），
# 目标链路三口全不通也拒绝 —— 切完全线 DOWN 比不切更糟。

def write_upstream_profile(name: str) -> None:
    path = shim.PROFILE_CONFIG
    body = {"version": 1, "profile": name, "hosts": dict(shim.UPSTREAM_PROFILES),
            "ports": list(shim.DEFAULT_PORTS), "updatedAtMs": int(time.time() * 1000)}
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(body, fh, ensure_ascii=False, indent=2)
        fh.write("\n")
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)                       # 先落盘再换名，别留半个档案
    os.chmod(path, 0o600)


def set_background_key(host: str, port: int) -> str:
    """comfy-cli 的 background 键跟着档案走；没有这个键就不代造（只报告）。"""
    cfg = os.path.join(COMFY_CLI_HOME, "config.ini")
    if not os.path.isfile(cfg):
        return f"没改：缺 {cfg}"
    with open(cfg, encoding="utf-8") as fh:
        txt = fh.read()
    line = re.search(r"^[ \t]*background[ \t]*=[ \t]*.*$", txt, re.M)
    if not line:
        return "没改：config.ini 里没有 background 键（不代造，doctor 会报 ERR）"
    inner = re.search(r"\(([^)]*)\)", line.group(0))
    parts = [x.strip() for x in inner.group(1).split(",")] if inner else []
    tail = parts[2] if len(parts) > 2 else "1"
    # 整行重写而不是只换括号内的片段：这样任何畸形写法（多括号、少字段）都被顺手纠正
    body = txt[:line.start()] + f"background = ({host}, {port}, {tail})" + txt[line.end():]
    tmp = cfg + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write(body)
    os.replace(tmp, cfg)
    return f"background = ({host}, {port}, {tail})"


def upstream_switch(target: str, dry_run: bool = False, as_json: bool = False,
                    log_path: str = "") -> int:
    """改偏好链路：CLI 与 TUI 热键共用这一个实现（判据不写两份）。

    log_path 非空 = 静默模式（TUI 里跑：不往终端 print，子进程输出也进日志，
    否则 launchctl 的几行会把 curses 画面搅花）。
    """
    cur = upstream_state()
    if target not in shim.UPSTREAM_PROFILES:
        raise Refused(f"未知档案 {target!r}；可选：" + " / ".join(shim.UPSTREAM_PROFILES))
    if os.path.isfile(shim.UPSTREAM_CONFIG):
        raise Refused(f"{shim.UPSTREAM_CONFIG} 钉死了上游 → 档案切不动通路 1；"
                      "它只服务测试与手工钉死，删掉后再切")
    sink = open(log_path, "a", encoding="utf-8") if log_path else None

    def say(msg: str = "") -> None:
        if sink:
            sink.write(msg + "\n")
            sink.flush()
        else:
            print(msg, flush=True)

    if target == cur["profile"]:
        say(f"✅ 档案已是 {target}（{cur['label']}）：无需切换")
        if sink:
            sink.close()
        return 0
    host = shim.UPSTREAM_PROFILES[target]
    want = [(host, p) for p in shim.DEFAULT_PORTS]
    with ThreadPoolExecutor(max_workers=len(want)) as ex:
        probed = list(ex.map(lambda hp: system_stats(*hp, timeout=4.0), want))
    if not any(u["up"] for u in probed):
        if sink:
            sink.close()
        raise Refused(f"{target}（{host}）的 {list(shim.DEFAULT_PORTS)} 全部不通 →"
                      " 切过去三条线会一起 DOWN："
                      + "；".join(f":{u['port']} {u['error']}" for u in probed))
    assert_no_running(f"改偏好链路（{cur['profile']} → {target}）")

    _inst, svc_loaded, svc_note = service_state()
    drift = service_drift() if _inst else []
    manual_proxy = proxy_pids(include_service=not svc_loaded)
    dsvc = design_service_info()
    design_manual = design_proxy_pids()
    shim_pids = managed_pids()
    ctl = shlex.quote(os.path.join(ROOT, "ctl.py"))

    # 非 shell 的两步（Python 写文件）按 do_install-service 的写法先讲清楚再做
    bg = expected_background()
    head = [(f"write {shim.PROFILE_CONFIG}",
             f"偏好链路 {cur['profile']}（{cur['label']}）→ {target}（{PROFILE_LABEL[target]}）："
             f"优先 {host}:{'/'.join(map(str, shim.DEFAULT_PORTS))}，逐实例仍自动回退到另一条链路"),
            (f"background → ({bg[0]}, {bg[1]}, 1)",
             "comfy-cli 的 jobs/run/logs 族直接连这个地址；不跟着改 = 通路 2 半刀切，doctor 判 ERR")]
    plan: list[dict] = []
    if _inst and drift:
        step(plan, [f"sync {', '.join(sorted(SERVICE_FILES))} → {SERVICE_DIR}"],
             "常驻服务跑受管副本（TCC），档案换了但副本还是旧代码 → 先对齐")
    if svc_loaded:
        step(plan, ["launchctl", "kickstart", "-k", f"{service_domain()}/{SERVICE_LABEL}"],
             f"通路 2 由 LaunchAgent 常驻（{svc_note}）：kickstart 重读档案，别 kill 主进程否则 KeepAlive 抢回来")
    elif manual_proxy:
        step(plan, ["kill", *map(str, manual_proxy)], "停掉手工起的转发器（占着 8188/8189/8190）")
        step(plan, ["rm", "-f", os.path.join(PIDS_DIR, "proxy.pid")], "清掉记账 pid 文件（判据一直是端口）")
        step(plan, [spawn_detached([sys.executable, PROXY_SRC, "--multi"],
                                   os.path.join(LOGS, "proxy.out.log"),
                                   os.path.join(PIDS_DIR, "proxy.pid"))],
             "按新档案重新起 --multi")
    else:
        say("ℹ️  通路 2 没在跑：不用重启，下次 ctl up / start 直接按新档案")
    if dsvc["loaded"]:
        step(plan, ["launchctl", "kickstart", "-k", f"{service_domain()}/{DESIGN_SERVICE_LABEL}"],
             f"第三条线常驻（{dsvc['note']}）：kickstart 后 Router 按新档案，亲和表随 upstreams 变化自动失效")
    elif design_manual:
        step(plan, ["kill", *map(str, design_manual)], "停掉手工起的 Design 反代（18188）")
        step(plan, [f"{ctl} design-up"], "按新档案重新起 18188")
    if shim_pids:
        step(plan, ["pkill", "-f", "python_embeded/python.exe"],
             f"通路 1 的 shim 只在 spawn 时读档案（pid {' '.join(map(str, shim_pids))}）："
             "0 running 才走到这里；主进程会 generation++ 重新 spawn，我方绝不代起")
    else:
        say("ℹ️  没有在跑的受管 shim：下次主进程 spawn 直接按新档案")

    if dry_run or as_json:
        full = [{"cmd": cmd, "why": why} for cmd, why in head] + plan
        return run_plan(full, True, as_json)

    for cmd, why in head:
        say(f"[→] {cmd}")
        say(f"     ↳ {why}")
    write_upstream_profile(target)
    say("     " + set_background_key(*bg))
    out = sink if sink else None
    rc = run_plan(plan, False, out=out)
    if rc:
        say(f"❌ 切换未收尾（exit {rc}）：档案已写，按上面的命令补齐重启，或 python3 {ctl} start")
    else:
        say(f"✅ 偏好链路已设为 {target}（{PROFILE_LABEL[target]}）→ 优先 {host}:{'/'.join(map(str, shim.DEFAULT_PORTS))}，"
            "逐实例按可达性自动回退")
        if svc_loaded or manual_proxy:
            got = wait_ports(LISTEN_PORTS, True, timeout=30.0)
            say(f"   端口复核：{got}" + ("" if len(got) == len(LISTEN_PORTS) else f"（缺 {sorted(set(LISTEN_PORTS) - set(got))}）"))
        say(f"   确认：python3 {ctl} doctor（档案行 + background 键 + 远端三盏灯）")
    if sink:
        sink.close()
    return rc


def do_upstream(args) -> int:
    st = upstream_state()
    if args.action == "sync-background":
        host, port = expected_background()
        if args.dry_run or args.json:
            return run_plan([{"cmd": f"background = ({host}, {port}, 1)",
                              "why": f"指向当前可达实例 {host}:{port}（comfy-cli config.ini）"}],
                            True, args.json)
        print(f"✅ {set_background_key(host, port)}")
        return 0
    if args.action == "set" and not args.profile:
        raise Refused("upstream set 要带档案名：" + " | ".join(shim.UPSTREAM_PROFILES))
    if args.action == "status":
        pinned = os.path.isfile(shim.UPSTREAM_CONFIG)
        ok_bg, detail_bg = background_key()
        rows = [("偏好链路", f"{st['profile']}（{st['label']}）→ "
                          + " ".join(f"{p}@{h}" for h, p in st["cluster"])),
                ("偏好档案文件", st["path"]),
                ("通路 1 托管 shim", "被 sidecar 钉死（档案切不动）" if pinned
                 else f"{managed_pids() or '没在跑'} —— 下次 spawn 按档案"),
                ("通路 2 转发器", f"{' / '.join(str(p) for p in LISTEN_PORTS if port_open(p)) or '没在听'}"
                                  f"（{'LaunchAgent' if service_state()[1] else '手工'}）"),
                ("通路 3 Design", f"18188 {'在听' if port_open(design_proxy.DEFAULT_PORT) else '没在听'}"),
                ("comfy-cli background", detail_bg + ("" if ok_bg else "  ⚠ 与当前可达实例不一致"))]
        if args.json:
            print(json.dumps({"profile": st["profile"], "label": st["label"],
                              "cluster": [[h, p] for h, p in st["cluster"]],
                              "path": st["path"], "sidecar_pinned": pinned,
                              "background": {"ok": ok_bg, "detail": detail_bg},
                              "listen": {str(p): port_open(p) for p in LISTEN_PORTS},
                              "design_listen": port_open(design_proxy.DEFAULT_PORT),
                              "shim_pids": managed_pids()}, ensure_ascii=False, indent=2))
            return 0
        for k, v in rows:
            print(f"  {k:20s} {v}")
        print(f"\n改偏好链路（两条入口自动回退，无需手切）：python3 "
              f"{shlex.quote(os.path.join(ROOT, 'ctl.py'))} "
              "upstream set lan|wan（需 0 running；--dry-run 先看计划）")
        return 0
    return upstream_switch(args.profile, args.dry_run, args.json)


def do_up(args) -> int:
    if not os.path.isfile(PROXY_SRC):
        raise Refused(f"缺 {PROXY_SRC}")
    ports = LISTEN_PORTS if args.multi else [args.port]
    live = [p for p in ports if port_open(p)]
    if len(live) == len(ports):
        print(f"proxy 已在听 {live}，无需再起（要换上游先 ctl down）")
        return 0
    if live:
        raise Refused(f"只有 {live} 在听、缺 {sorted(set(ports) - set(live))}："
                      "半套监听会让 comfy-cli 的 models 族随机失败。先 python3 ctl.py down 再 up")
    if not args.multi and args.port not in LISTEN_PORTS:
        print(f"ℹ️  只转发 127.0.0.1:{args.port}：comfy-cli 的 models 族硬编码 8188，"
              "换端口只为调试（常规用 --multi）")
    conf = ["--multi"] if args.multi else ["--listen", f"127.0.0.1:{args.port}", "--target", args.target]
    out = os.path.join(LOGS, "proxy.out.log")
    pidfile = os.path.join(PIDS_DIR, "proxy.pid")
    plan = [{"cmd": f"mkdir -p {shlex.quote(PIDS_DIR)} {shlex.quote(os.path.dirname(out))}; "
                    + spawn_detached([sys.executable, PROXY_SRC] + conf, out, pidfile),
             "why": "proxy 是通路 2 的必经件（models 族硬编码回落 8188），开新会话常驻；"
                    "pid 文件只为 status 显示，成败一律按端口判"}]
    plan.append({"cmd": f"python3 {os.path.join(ROOT, 'ctl.py')} tail --src proxy --since 60s --max 5",
                 "why": "确认 listen / heartbeat 事件（人能看到它在起作用）"})
    rc = run_plan(plan, args.dry_run or args.json, args.json)
    if rc or args.dry_run or args.json:
        return rc
    got = wait_ports(ports, True)
    if len(got) == len(ports):
        cl = upstream_cluster()
        print(f"✅ {got} 全部在听 → {'/'.join(dict.fromkeys(h for h, _ in cl))}"
              f":{'/'.join(str(p) for _, p in cl)}；事件流 {os.path.join(LOGS, 'h3-proxy.log')}")
        return 0
    print(f"❌ 只有 {got} 起来了：{os.path.join(PIDS_DIR, 'proxy.pid')} 记的 pid 可能已退出"
          f"（stdout 见 {out}）", file=sys.stderr)
    return 1


def do_launch(args) -> int:
    real = os.path.realpath(args.bundle) if args.bundle else ""
    if real.startswith("/Applications/"):
        raise Refused("/Applications/LibTV.app 里的 asar 未打补丁：从它启动 → 本机 H3 起不来"
                      "（runtime-start-timeout）。只从 /tmp 下发现的补丁副本启动；"
                      "副本被清了先 python3 ctl.py build --seed --deploy")
    bs = bundles()
    if not bs:
        raise Refused("/tmp 下没有 LibTV-*.app 补丁副本 → python3 ctl.py build --deploy --seed")
    b = bundle_at(real) if real else active_bundle(bs)
    if b is None:
        raise Refused(f"{args.bundle} 不在发现的副本里；可选："
                      + "、".join(os.path.basename(x["path"]) for x in bs))
    ok = patched_bundles()
    if not ok:
        raise Refused("没有副本通过锚点判定（补丁不在或被回滚过）→ python3 ctl.py build --deploy")
    if b["path"] not in [x["path"] for x in ok]:
        raise Refused(f"{os.path.basename(b['path'])} 补丁锚点不全 → 可启动的只有 "
                      + "、".join(os.path.basename(x["path"]) for x in ok))
    live = [x for x in ok if x["pids"]]
    if live and not args.force:
        raise Refused("已有补丁副本在跑：" + "; ".join(
            f"{os.path.basename(x['path'])} pid={x['pids'][0]}" for x in live)
            + "\n  它们共用同一个受管 local-h3（同一份任务台账），并行会互相踩。"
              "确认要再起一个才用 --force")
    run = running_tasks()
    if run:
        print(f"ℹ️  有 {len(run)} 个 attempt 在跑：启动新副本不会打断它们，"
              "但此刻别 build --deploy / 别 pkill shim")
    a = sha(BUILD_ASAR)
    if a and a != b["sha"]:
        print(f"⚠️ 即将启动的副本（…{(b['sha'] or '')[:8]}）≠ 仓库产物（…{a[:8]}）："
              "用的是旧补丁。要拉平：先退出该 app（ctl down 不管主进程），再 python3 ctl.py build --deploy")
    if not os.path.isfile(INSTALLER):
        print(f"ℹ️  缺 {INSTALLER} 占位件：首次启动会走 vendor 回退链重建 local-h3/（约 1 分钟）")
    plan = [{"cmd": f"open {shlex.quote(b['path'])}",
             "why": f"补丁副本 {os.path.basename(b['path'])}（asar …{(b['sha'] or '')[:8]}）；"
                    "shim 由主进程自己 spawn，ctl 绝不代起"}]
    rc = run_plan(plan, args.dry_run or args.json, args.json)
    if rc or args.dry_run or args.json:
        return rc
    pid = app_pid(b["path"])
    if pid is None:
        print(f"❌ {os.path.basename(b['path'])} 没按可执行路径出现：启动失败\n"
              f"   等满 180 s 仍无进程。首次启动一份新拷贝的 bundle 要先过 syspolicyd 评估 + "
              "local-h3 重建，可能更久；先自己确认：\n"
              f"     pgrep -fl {shlex.quote(os.path.join(b['path'], 'Contents/MacOS'))}\n"
              "   确实没起来就查 main*.log 与 python3 ctl.py explain", file=sys.stderr)
        return 1
    print(f"✅ {os.path.basename(b['path'])} pid={pid}")
    if args.wait:
        until = time.time() + args.wait
        while time.time() < until:
            if managed_pids():
                print(f"受管 shim 已被主进程 spawn：pid={' '.join(map(str, managed_pids()))}")
                break
            time.sleep(1)
        else:
            print("⚠️ 等待窗口内没看到受管 shim —— 主进程可能还在装/校验，或补丁没放行："
                  "python3 ctl.py tail --src shim --since 5m")
    print("看它是否在起作用：python3 ctl.py tail --src shim,main --since 5m --follow")
    return 0


def do_start(args) -> int:
    """一键启动：两条通路缺什么补什么，然后把 TUI 顶上（幂等，已在跑的不重复起）。

    顺序是刻意的：先 proxy（不依赖 GUI、失败也能立刻在 TUI 上看见）→ 再补丁副本
    （shim 只能由主进程 spawn）→ 最后进 TUI。这里不 pkill、不碰远端、不碰 /Applications。
    """
    ns = argparse.Namespace
    rc = 0

    def say(*msg) -> None:
        print(*msg, flush=True)          # 管道/CI 下 stdout 全缓冲，会把 stderr 的拒绝甩到最前面

    say("== 一键启动（缺什么补什么）==")

    if args.no_proxy:
        say("·  跳过通路 2（--no-proxy）")
    else:
        inst, loaded, _ = service_state()
        drift = service_drift() if inst else []
        live = [p for p in LISTEN_PORTS if port_open(p)]
        if inst and drift:
            # 常驻服务跑的是 local-h3/proxy/ 那份副本（TCC），过期就仍在跑旧代码：
            # 跟「端口在听」无关，必须按文件判 —— 修它本来要手工 install-service --force
            say(f"ℹ️  常驻 proxy 副本过期（{', '.join(drift)}）→ 同步并重启服务")
            if args.dry_run:
                do_install_service(ns(force=True, dry_run=True, json=False))
            else:
                rc = do_install_service(ns(force=True, dry_run=False, json=False)) or rc
                live = [p for p in LISTEN_PORTS if port_open(p)]
        elif len(live) == len(LISTEN_PORTS):
            say(f"✅ 通路 2 转发器已在听 {live}")
        elif args.dry_run:
            say(f"ℹ️  通路 2 端口不齐（在听 {live}）→ 将执行 ctl up")
        elif inst and loaded:
            # plist 装好了但端口不齐：launchd 要么在退避重试、要么绑不上，kickstart 一次最省事
            say(f"ℹ️  {SERVICE_LABEL} 已加载但端口不齐（在听 {live}）→ launchctl kickstart 重拉")
            subprocess.run(["launchctl", "kickstart", "-k",
                            f"{service_domain()}/{SERVICE_LABEL}"],
                           capture_output=True, text=True)
            live = wait_ports(LISTEN_PORTS, True, timeout=20)
            if len(live) != len(LISTEN_PORTS):
                say(f"⚠️  端口仍不齐 {live}：看 {os.path.join(LOGS, 'proxy.err.log')}，"
                    "或 python3 ctl.py down && python3 ctl.py up")
                rc = 1
            else:
                say(f"✅ 通路 2 转发器已恢复 {live}")
        elif inst:
            say(f"ℹ️  {SERVICE_LABEL} 的 plist 在但未加载 → 重新 bootstrap")
            rc = do_install_service(ns(force=False, dry_run=False, json=False)) or rc
            live = [p for p in LISTEN_PORTS if port_open(p)]
            if len(live) != len(LISTEN_PORTS):
                say(f"⚠️  服务装载后端口仍不齐 {live}：看 {LOGS}/proxy.err.log")
                rc = 1
        else:
            rc = do_up(ns(multi=True, port=8188, target="",
                          dry_run=args.dry_run, json=False)) or rc

    if args.no_app:
        say("·  跳过通路 1 的补丁副本（--no-app）")
    else:
        ok = patched_bundles()
        live_b = [b for b in ok if b["pids"]]
        if live_b:
            say(f"✅ 补丁副本已在跑：{os.path.basename(live_b[0]['path'])} "
                f"pid={live_b[0]['pids'][0]}（不重复起，多副本会共用同一份任务台账）")
        elif not ok:
            raise Refused("/tmp 下没有可启动的补丁副本 → python3 ctl.py build --deploy --seed")
        elif pgrep(re.escape("/Applications/LibTV.app/Contents/MacOS/LibTV")):
            raise Refused("/Applications/LibTV.app（原版 asar）正在跑，open 补丁副本只会激活它 → "
                          "本机 H3 起不来。先 ⌘Q 退出原版再 start")
        else:
            rc = do_launch(ns(bundle=args.bundle, force=False, wait=args.wait,
                              dry_run=args.dry_run, json=False)) or rc

    if args.dry_run:
        say("ℹ️  --dry-run：只打印计划，不进 TUI")
        return rc
    if rc:
        say("⚠️  有步骤没到位：TUI 里能直接看到哪盏灯不亮（1-9 钻取事件）")

    tui_args = ns(src=args.src, since=args.since, level=args.level,
                  events=args.events, refresh=args.refresh)
    if args.once or not (sys.stdin.isatty() and sys.stdout.isatty()):
        return do_snapshot(ns(since=args.since, src=args.src, events=args.events,
                              level=args.level, width=100, inspect=0, noise=False,
                              json=False)) or rc
    return do_tui(tui_args) or rc


def do_down(args) -> int:
    plan: list[dict] = []
    _inst, loaded, note = service_state()
    # 已加载的服务由 bootout 停止；别先 kill 主进程，否则 KeepAlive 会立刻把它拉回来。
    pids = proxy_pids(include_service=not loaded)
    if loaded:
        step(plan, ["launchctl", "bootout", f"{service_domain()}/{SERVICE_LABEL}"],
             f"临时停止 LaunchAgent（{note}）：plist 保留，start 或 install-service 可重新装载")
    if pids:
        step(plan, ["kill", *map(str, pids)], "只停本项目的 proxy（通路 2 转发器）")
    if loaded or pids:
        step(plan, ["rm", "-f", os.path.join(PIDS_DIR, "proxy.pid")],
             "清掉我方记账用的 pid 文件（起停判据一直是端口，不留过期 pid 误导 status）")
    if not loaded and not pids:
        print("没有在跑的 proxy（ctl 只认本项目的 proxy.py，不匹配 shim 或其他项目）")
    if args.shim:
        assert_no_running("pkill shim")
        if managed_pids():
            step(plan, ["pkill", "-f", "python_embeded/python.exe"],
                 "重载开关：主进程会 generation++ 重新 spawn（别手工 spawn）")
        else:
            print("没有在跑的受管 shim")
    else:
        print("只停 proxy。要重载 shim 得显式 --shim，且 0 running 才放行——shim 归主进程管")
    rc = run_plan(plan, args.dry_run or args.json, args.json)
    if rc or args.dry_run or args.json:
        return rc
    still = [p for p in LISTEN_PORTS if port_open(p)]
    print("✅ 8188/8189/8190 已释放" if not still
          else f"⚠️ 仍在听 {still}：不是 ctl 起的进程（ctl status 看端口占用者）")
    return 0


def do_install_service(args) -> int:
    if not os.path.isfile(PROXY_SRC):
        raise Refused(f"缺 {PROXY_SRC}")
    inst, loaded, note = service_state()
    if loaded and not args.force:
        print(f"✅ 服务已在跑：{SERVICE_LABEL}（{note}）—— 要换 plist 先 uninstall-service 再装")
        return 0
    # loaded 时服务进程由下面的 bootout 停；这里只列需要让位的手工 proxy。
    pids = proxy_pids(include_service=not loaded)
    plan: list[dict] = []
    if pids:
        assert_no_running("把手工起的 proxy 换成 LaunchAgent")
        step(plan, ["kill", *map(str, pids)],
             "先让位：手工起的 proxy 占着 8188/8189/8190，服务 bind 不上会被 KeepAlive 反复重启")
        step(plan, ["rm", "-f", os.path.join(PIDS_DIR, "proxy.pid")],
             "清掉手工记账的 pid 文件，此后端口归属由 launchd 说")
    if loaded:
        step(plan, ["launchctl", "bootout", f"{service_domain()}/{SERVICE_LABEL}"],
             "已加载先摘掉 —— plist 改了必须重新 bootstrap 才生效")
    body = plistlib.dumps(service_plist(), fmt=plistlib.FMT_XML).decode()
    launch = ["launchctl", "bootstrap", service_domain(), SERVICE_PLIST]
    extras = [(f"sync {', '.join(sorted(SERVICE_FILES))} → {SERVICE_DIR}",
               "launchd 起的进程没有 ~/Documents 的 TCC 授权（实测 Operation not permitted），"
               "所以服务跑受管副本；proxy.py 会 import shim，两个一起放"),
              (f"write {SERVICE_PLIST}",
               f"0644，{len(body)} B：RunAtLoad + KeepAlive(15s) + H3_LOG_DIR 钉死"),
              (" ".join(launch), "装载并立刻起跑")]
    if args.dry_run or args.json:
        if args.json:
            print(json.dumps({"label": SERVICE_LABEL, "plist": SERVICE_PLIST,
                              "job": service_plist(), "run_from": SERVICE_DIR,
                              "drift": service_drift(), "would_stop_proxy": pids,
                              "service": note}, ensure_ascii=False, indent=2))
        for cmd, why in extras:
            plan.append({"cmd": cmd, "why": why})
        return run_plan(plan, True, args.json)
    rc = run_plan(plan, False)
    if rc:
        print(f"❌ 前置清理失败（exit {rc}），未改写 plist", file=sys.stderr)
        return rc
    for cmd, why in extras[:2]:
        print(f"[→] {cmd}")
        print(f"     ↳ {why}")
    deploy_service_files()
    os.makedirs(LAUNCH_AGENTS, exist_ok=True)
    os.makedirs(LOGS, exist_ok=True)
    with open(SERVICE_PLIST, "w", encoding="utf-8") as fh:
        fh.write(body)
    os.chmod(SERVICE_PLIST, 0o644)
    print(f"[→] {extras[2][0]}")
    bad = launchd_bootstrap(SERVICE_PLIST)
    if bad[0]:
        print(f"❌ 装载失败：{bad[1]}\n"
              f"   plist 留在 {SERVICE_PLIST}，可 uninstall-service 清掉或手工 ctl up 先用着", file=sys.stderr)
        return 1
    got = wait_ports(LISTEN_PORTS, True, timeout=30.0)      # KeepAlive 首次起跑可能慢
    inst, loaded, note = service_state()
    if loaded and len(got) == len(LISTEN_PORTS):
        ups = upstream_cluster()
        print(f"✅ {SERVICE_LABEL} {note}；{got} 在听 → "
              f"{'/'.join(dict.fromkeys(h for h, _ in ups))}"
              f":{'/'.join(str(p) for _, p in ups)}")
        print(f"   plist: {SERVICE_PLIST}")
        print("   想验常驻：kill 掉那个 pid，15 s 内 launchd 会重新拉起（ctl snapshot 的 proxy 灯会先 ⚠ 后 ✓）")
        return 0
    print(f"⚠️ 服务态：{note}；端口只起了 {got}（缺 {sorted(set(LISTEN_PORTS) - set(got))}）。\n"
          f"   看 {os.path.join(LOGS, 'proxy.err.log')} 与 `launchctl print {service_domain()}/{SERVICE_LABEL}`；"
          f"急着用可以 uninstall-service 后 ctl up", file=sys.stderr)
    return 1


def do_uninstall_service(args) -> int:
    inst, loaded, note = service_state()
    if not inst:
        print("没装过服务（plist 不在），无需卸载")
        return 0
    plan: list[dict] = []
    if loaded:
        step(plan, ["launchctl", "bootout", f"{service_domain()}/{SERVICE_LABEL}"],
             "停 job 并从 launchd 摘掉 —— 会顺带杀掉 proxy，8188/8189/8190 随之释放")
    step(plan, ["rm", "-f", SERVICE_PLIST],
         "只删 plist；logs/h3-proxy.log 与 proxy.out.log 是历史事件流，不删")
    rc = run_plan(plan, args.dry_run or args.json, args.json)
    if rc or args.dry_run or args.json:
        return rc
    inst2, loaded2, note2 = service_state()
    still = [p for p in LISTEN_PORTS if port_open(p)]
    if inst2 or loaded2:
        print(f"❌ 仍在：{'plist 还在' if inst2 else ''} {note2}", file=sys.stderr)
        return 1
    print(f"✅ 已卸载（{note}）"
          + (f"；⚠️ 端口仍被 {still} 占着（不是我方的？ctl status 看占用者）" if still
             else "；通路 2 要再用得手工 python3 ctl.py up"))
    return 0


def do_rollback(args) -> int:
    v = sha(VENDOR_ASAR)
    if not v:
        raise Refused(f"缺 {VENDOR_ASAR}（原版备份）→ 无从回滚")
    if args.all:
        gate_deploy("--all 回滚全部副本")
        targets = bundles()
    else:
        b = bundle_at(args.bundle) if args.bundle else active_bundle()
        if b is None:
            raise Refused("没有 /tmp 下的 LibTV-*.app 副本可回滚")
        targets = [b]
        if b["pids"]:
            assert_no_running("回滚正在跑的副本")     # §8.6：有 running 一律拒绝改运行体
            if not args.allow_running:
                raise Refused(f"{os.path.basename(b['path'])} 正在跑：asar 换了也不会重载。"
                              "先退出该 app（ctl down 不管主进程），确认要改再 --allow-running")
    plan: list[dict] = []
    for b in targets:
        bak = os.path.join(ROOT, "build", f"app.asar.patched.from-{os.path.basename(b['path'])}"
                          + "-" + time.strftime("%H%M%S"))
        step(plan, ["cp", b["asar"], bak], "先留住补丁版：rollback 本身可以再撤销")
        step(plan, ["cp", VENDOR_ASAR, b["asar"]],
             f"{os.path.basename(b['path'])} 回到原版形态（…{v[:8]}），本机 H3 随之失效")
    if args.purge:
        if not args.i_know:
            raise Refused("--purge 会 rm -rf 整个受管目录（任务台账 + 产物 + 受管 shim），"
                          "必须同时给 --i-know-what-im-doing=delete-local-h3")
        assert_no_running("--purge")
        if any(x["pids"] for x in bundles()):
            raise Refused("LibTV 还在跑 → 清 local-h3 会边清边建；先退出补丁副本")
        if not os.path.isdir(MANAGED):
            print(f"{MANAGED} 不在，无需 --purge")
        else:
            step(plan, ["rm", "-rf", MANAGED],
                 "清掉伪造安装树（§8.4）；下次启动主进程会重新 claim/install")
    rc = run_plan(plan, args.dry_run or args.json, args.json)
    if rc or args.dry_run or args.json:
        return rc
    print("回滚后这个副本不能再开（原版 = 托管环境起不来）："
          "要么用 /Applications 的原版（放弃本机 H3），要么 python3 ctl.py build --deploy 重打补丁")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(prog="ctl", description="LibTV 本地代理统一入口（当前为只读体检与可观测）")
    sub = ap.add_subparsers(dest="cmd", required=True)
    # 只读观察类命令共用：缓存旁路（TUI/CI 里想让每一屏都是现跑的就加它）
    obs = argparse.ArgumentParser(add_help=False)
    obs.add_argument("--no-cache", dest="no_cache", action="store_true",
                     help="绕过锚点 / 远端退避 / 日志游标缓存，全部现跑（等价 H3_CTL_NO_CACHE=1）")
    for name, help_txt in [("doctor", "体检：补丁 / 产物一致性 / proxy / 远端 / 台账"),
                           ("status", "现场：进程 / 端口 / 任务 / 日志")]:
        p = sub.add_parser(name, help=help_txt, parents=[obs])
        p.add_argument("--json", action="store_true")

    t = sub.add_parser("tail", help="合流读事件流（shim / proxy / 主进程白名单）", parents=[obs])
    t.add_argument("--src", default="shim,proxy,main", help="逗号分隔：shim,proxy,main,design")
    t.add_argument("--since", default="30m", help="90s / 15m / 2h / 3d")
    t.add_argument("--level", choices=["debug", "info", "warn", "error"])
    t.add_argument("--scope", help="按 scope 或 msg 子串过滤")
    t.add_argument("--grep", help="按事件 JSON 子串过滤")
    t.add_argument("--attempt", help="只看某个 attemptId / operationId 相关事件")
    t.add_argument("--max", type=int, default=120)
    t.add_argument("--follow", action="store_true")
    t.add_argument("--json", action="store_true")

    x = sub.add_parser("explain", help="事件流 × 台账 × 失效表 → 根因候选（给 AI 用）", parents=[obs])
    x.add_argument("--since", default="60m")
    x.add_argument("--json", action="store_true")

    sn = sub.add_parser("snapshot", help="一屏只读快照：三盏灯 + 远端 + 台账 + 合流时间线", parents=[obs])
    sn.add_argument("--src", default="shim,proxy,main", help="逗号分隔：shim,proxy,main,design")
    sn.add_argument("--since", default="30m")
    sn.add_argument("--level", choices=["debug", "info", "warn", "error"], default="")
    sn.add_argument("--events", type=int, default=10, help="时间线只留最新的 N 条")
    sn.add_argument("--inspect", type=int, default=0, help="钻取时间线第 N 条，打印完整事件 JSON")
    sn.add_argument("--noise", action="store_true",
                    help="时间线不折叠 proxy 连接级事件（默认折叠，避免刷屏）")
    sn.add_argument("--width", type=int, default=100)
    sn.add_argument("--json", action="store_true")
    sn.add_argument("--task", default="", help="Design 任务/prompt id 或前缀；多个匹配取最新，默认最新一次")

    sm = sub.add_parser("smoke", help="真跑之后的冒烟判定（只读）：契约事件链 + 失败码缺席 "
                                      "+ 台账终态 + 产物不变量 + 成片回流", parents=[obs])
    sm.add_argument("--since", default="3h")
    sm.add_argument("--attempt", type=int, default=0, help="判定指定 ordinal（默认 = 窗口内最新）")
    sm.add_argument("--limit", type=int, default=30, help="读台账的条数上限")
    sm.add_argument("--json", action="store_true")

    tu = sub.add_parser("tui", help="curses 实时版 snapshot（同一份取数，不另造展示协议）", parents=[obs])
    tu.add_argument("--src", default="shim,proxy,main", help="逗号分隔：shim,proxy,main,design")
    tu.add_argument("--since", default="30m")
    tu.add_argument("--level", choices=["debug", "info", "warn", "error"], default="")
    tu.add_argument("--events", type=int, default=10)
    tu.add_argument("--refresh", type=int, default=3,
                    help="热半屏（日志游标 + 台账）的刷新间隔秒，下限 2；取数在后台线程跑，"
                         "界面不阻塞。体检与进程/服务现场按 COLD_TTL 复用，"
                         "锚点按内容指纹缓存、远端按 TTL/退避，r 键全部作废重跑")
    tu.add_argument("--noise", action="store_true",
                    help="时间线不折叠 proxy 连接级事件（TUI 里 n 键随时切换）")
    tu.add_argument("--task", default="", help="初始选中的 Design 任务/prompt id 或前缀")

    # 写操作：一律 --dry-run 先看命令、--json 给 TUI/CI；前置断言在函数里，不在人身上
    gen = sub.add_parser("generate", help="驱动补丁副本的画布提交一次生成（§9 可重放的生成）："
                                          "只贴提示词 + 按 Return，不 spawn shim、不碰远端")
    gen.add_argument("--prompt", default=DEFAULT_PROMPT)
    gen.add_argument("--require", default=GENERATE_TOKEN,
                     help="提示词里必须出现的令牌，防误走云端链路；置空关闭该闸")
    gen.add_argument("--appear", type=int, default=180, help="等台账出现新 attempt 的秒数")
    gen.add_argument("--find-timeout", dest="find_timeout", type=int, default=90,
                     help="枚举不到提交对时的重试窗口（默认 90 s；每轮重试前先确认台账没有新 attempt）")
    gen.add_argument("--tab", default="",
                     help="枚举不到时按这个名字用 CGEvent 真点顶部标签页再重试（标签是 React，AXPress 无效）")
    gen.add_argument("--wait", type=int, default=600, help="等新 attempt 落终态的秒数")
    gen.add_argument("--no-wait", dest="no_wait", action="store_true",
                     help="确认新 attempt 出现就返回（后面交给 ctl smoke 判定）")
    gen.add_argument("--allow-parallel", dest="allow_parallel", action="store_true",
                     help="已有 attempt 在跑仍提交（§11.2 并行验收专用；默认拒绝）")
    gen.add_argument("--dry-run", dest="dry_run", action="store_true")
    gen.add_argument("--json", action="store_true")

    b = sub.add_parser("build", help="跑补丁流水线（build.sh），跑完强制锚点复检 + 部署 shim")
    b.add_argument("--deploy", action="store_true", help="产物装进运行副本（需 0 running 且副本已退出）")
    b.add_argument("--seed", action="store_true", help="运行副本缺失时复制一份（默认 /Applications，仅 --deploy 有效）")
    b.add_argument("--seed-from", help="指定 seed 来源 app（用于尚未安装到 /Applications 的官方新版）")
    b.add_argument("--orig", help="指定原版 app.asar（其同名 .unpacked 必须配对），用于新版预检构建")
    b.add_argument("--bundle", help="指定运行副本（默认 = 正在跑的 / 最新的 LibTV-*.app）")
    b.add_argument("--no-shim", dest="no_shim", action="store_true", help="跳过受管 shim 部署")
    b.add_argument("--dry-run", dest="dry_run", action="store_true")
    b.add_argument("--json", action="store_true")

    u = sub.add_parser("up", help="起 proxy.py --multi（通路 2 的 models 族必经件）")
    u.add_argument("--multi", default=True, action="store_true", help="8188/8189/8190 → 8000/8001/8002")
    u.add_argument("--no-multi", dest="multi", action="store_false")
    u.add_argument("--port", type=int, default=8188, help="单条转发时的监听端口")
    u.add_argument("--target", default="", help="单条转发时的远端 host:port（默认按偏好链路自动解析）")
    u.add_argument("--dry-run", dest="dry_run", action="store_true")
    u.add_argument("--json", action="store_true")

    upf = sub.add_parser("upstream",
                         help="看/改偏好链路（同一批实例自动在两条物理链路间回退）+ 同步 background")
    upf.add_argument("action", choices=["status", "set", "sync-background"])
    upf.add_argument("profile", nargs="?", default="",
                     help="set 用：lan（10.203.3.52）| wan（121.17.49.99），仅指定偏好链路")
    upf.add_argument("--dry-run", dest="dry_run", action="store_true")
    upf.add_argument("--json", action="store_true")

    sv = sub.add_parser("install-service",
                        help="把 proxy 装成 LaunchAgent（RunAtLoad + KeepAlive，开机自启、崩了自动拉）")
    sv.add_argument("--force", action="store_true",
                    help="服务已在跑也要重写 plist 并重新 bootstrap")
    sv.add_argument("--dry-run", dest="dry_run", action="store_true")
    sv.add_argument("--json", action="store_true")

    us = sub.add_parser("uninstall-service", help="bootout 并删 plist（端口随之释放，日志不动）")
    us.add_argument("--dry-run", dest="dry_run", action="store_true")
    us.add_argument("--json", action="store_true")

    du = sub.add_parser("design-up", help="起 MiniMax Design 的 18188 伪装后端并预置安装态")
    du.add_argument("--prepare-only", action="store_true", help="只写 current.json/.ready，不启动反代")
    du.add_argument("--data-dir", default=design_proxy.DEFAULT_DATA_DIR)
    du.add_argument("--install-dir", default="", help="自定义托管安装根（默认=data-dir）")
    du.add_argument("--plugin-dir", default=design_proxy.DEFAULT_PLUGIN_DIR)
    du.add_argument("--bundle-target", default="", help="默认按当前平台选择，如 darwin-arm64")
    du.add_argument("--port", type=int, default=18188)
    du.add_argument("--upstream", action="append", help="host:port，可重复；默认 8000/8001/8002")
    du.add_argument("--dry-run", dest="dry_run", action="store_true")
    du.add_argument("--json", action="store_true")

    dd = sub.add_parser("design-down", help="停 Design 伪装后端；可选清除我方伪造的安装态")
    dd.add_argument("--data-dir", default=design_proxy.DEFAULT_DATA_DIR)
    dd.add_argument("--install-dir", default="")
    dd.add_argument("--plugin-dir", default=design_proxy.DEFAULT_PLUGIN_DIR)
    dd.add_argument("--bundle-target", default="")
    dd.add_argument("--purge-state", action="store_true",
                    help="只删 managedBy=libtv-local-proxy 的 current.json/.ready，保留 userdata")
    dd.add_argument("--dry-run", dest="dry_run", action="store_true")
    dd.add_argument("--json", action="store_true")

    ds = sub.add_parser("design-status", help="查看 Design 18188 反代与状态文件")
    ds.add_argument("--data-dir", default=design_proxy.DEFAULT_DATA_DIR)
    ds.add_argument("--install-dir", default="")
    ds.add_argument("--plugin-dir", default=design_proxy.DEFAULT_PLUGIN_DIR)
    ds.add_argument("--port", type=int, default=18188)
    ds.add_argument("--json", action="store_true")

    dh = sub.add_parser(
        "design-models",
        help="管理全部 28 个官方视频/图片/音频模板的可逆派生图与 featured installs 映射")
    dh.add_argument("action", choices=(
        "status-all", "enable-all", "disable-all",
        "preflight-enable", "preflight-disable"))
    dh.add_argument("--data-dir", default=design_proxy.DEFAULT_DATA_DIR)
    dh.add_argument("--gateway", default=design_proxy.DEFAULT_GATEWAY)
    dh.add_argument("--featured-zh", default="", help="离线中文 featured catalog/item JSON")
    dh.add_argument("--featured-en", default="", help="离线英文 featured catalog/item JSON")
    dh.add_argument("--dry-run", dest="dry_run", action="store_true")
    dh.add_argument("--json", action="store_true", help="enable-all/disable-all 时只出计划，不执行")

    dsv = sub.add_parser("design-install-service",
                         help="把 Design 18188 反代装成 LaunchAgent（RunAtLoad + KeepAlive；"
                              "跑状态根下的副本，避开 launchd 没有 ~/Documents 的 TCC 授权）")
    dsv.add_argument("--force", action="store_true",
                     help="服务已在跑也要重写副本/plist 并重新 bootstrap"
                          "（改了 runtime/design_proxy.py 或 shim.py 后必须）")
    dsv.add_argument("--data-dir", default=design_proxy.DEFAULT_DATA_DIR)
    dsv.add_argument("--install-dir", default="")
    dsv.add_argument("--port", type=int, default=18188)
    dsv.add_argument("--dry-run", dest="dry_run", action="store_true")
    dsv.add_argument("--json", action="store_true")

    dusv = sub.add_parser("design-uninstall-service",
                          help="bootout Design 服务并删 plist（18188 随之释放；副本与事件流不动）")
    dusv.add_argument("--port", type=int, default=18188)
    dusv.add_argument("--dry-run", dest="dry_run", action="store_true")
    dusv.add_argument("--json", action="store_true")

    la = sub.add_parser("launch", help="从补丁副本启动 LibTV（/Applications 一律拒绝）")
    la.add_argument("--bundle", help="指定副本（默认 = 正在跑的 / 最新的补丁副本）")
    la.add_argument("--force", action="store_true", help="已有补丁副本在跑时仍要再起一个")
    la.add_argument("--wait", type=int, default=0, metavar="SEC",
                    help="等主进程 spawn 受管 shim（0 = 不等）")
    la.add_argument("--dry-run", dest="dry_run", action="store_true")
    la.add_argument("--json", action="store_true")

    stp = sub.add_parser("start", help="一键启动：补齐通路 2 转发器（副本过期自动同步重启）+ 补丁副本，"
                                      "然后进 TUI（幂等）", parents=[obs])
    stp.add_argument("--no-proxy", dest="no_proxy", action="store_true", help="只保证通路 1（不起 proxy）")
    stp.add_argument("--no-app", dest="no_app", action="store_true", help="只保证通路 2（不启动补丁副本）")
    stp.add_argument("--bundle", help="指定补丁副本（默认 = 正在跑的 / 最新的）")
    stp.add_argument("--wait", type=int, default=0, metavar="SEC",
                     help="等主进程 spawn 受管 shim 的秒数（0 = 不等：shim 是懒 spawn，"
                          "画布里第一次用本机 H3 才起，等也等不到）")
    stp.add_argument("--once", action="store_true", help="不常驻 TUI，只打印一屏 snapshot")
    stp.add_argument("--src", default="shim,proxy,main", help="逗号分隔：shim,proxy,main,design")
    stp.add_argument("--since", default="30m")
    stp.add_argument("--level", choices=["debug", "info", "warn", "error"], default="")
    stp.add_argument("--events", type=int, default=10)
    stp.add_argument("--refresh", type=int, default=3, help="进 TUI 后的刷新间隔秒（热半屏）")
    stp.add_argument("--dry-run", dest="dry_run", action="store_true")

    d = sub.add_parser("down", help="停 proxy；重载 shim 需显式 --shim 且 0 running")
    d.add_argument("--shim", action="store_true", help="pkill 受管 shim（触发 generation++ 重新 spawn）")
    d.add_argument("--dry-run", dest="dry_run", action="store_true")
    d.add_argument("--json", action="store_true")

    r = sub.add_parser("rollback", help="把 vendor 原版拷回补丁副本；清受管树要 --purge")
    r.add_argument("--bundle", help="指定副本（默认 = 正在跑的 / 最新的）")
    r.add_argument("--all", action="store_true", help="回滚所有 /tmp 副本（需 0 running）")
    r.add_argument("--allow-running", dest="allow_running", action="store_true",
                   help="副本在跑时也回滚（仅在 0 running 时放行）")
    r.add_argument("--purge", action="store_true", help=f"破坏性：rm -rf {MANAGED}")
    r.add_argument("--i-know-what-im-doing", dest="i_know", default="", metavar="PHRASE",
                   help="非空即确认 --purge")
    r.add_argument("--dry-run", dest="dry_run", action="store_true")
    r.add_argument("--json", action="store_true")

    args = ap.parse_args()
    if getattr(args, "no_cache", False):          # 只读观察类命令的缓存旁路
        global _NO_CACHE
        _NO_CACHE = True

    if args.cmd == "tail":
        return do_tail(args)
    if args.cmd == "explain":
        return do_explain(args)
    if args.cmd == "design-status":
        return do_design_status(args)
    if args.cmd == "design-models":
        try:
            return do_design_models(args)
        except (Refused, design_proxy.DesignError) as exc:
            print(f"❌ 拒绝 {args.cmd}：{exc}", file=sys.stderr)
            return 1
    if args.cmd == "snapshot":
        return do_snapshot(args)
    if args.cmd == "smoke":
        return do_smoke(args)
    if args.cmd == "tui":
        return do_tui(args)
    if args.cmd in ("build", "up", "install-service", "uninstall-service",
                    "design-up", "design-down", "design-install-service",
                    "design-uninstall-service", "launch", "start", "down", "rollback", "generate",
                    "upstream"):
        fn = {"build": do_build, "up": do_up, "install-service": do_install_service,
              "uninstall-service": do_uninstall_service, "design-up": do_design_up,
              "design-down": do_design_down,
              "design-install-service": do_design_install_service,
              "design-uninstall-service": do_design_uninstall_service,
              "launch": do_launch, "start": do_start,
              "down": do_down, "rollback": do_rollback, "generate": do_generate,
              "upstream": do_upstream}[args.cmd]
        try:
            return fn(args)
        except Refused as exc:
            print(f"❌ 拒绝 {args.cmd}：{exc}", file=sys.stderr)
            return 1

    if args.cmd == "doctor":
        checks, extra = doctor(force=True)      # 命令行体检：锚点与远端都现跑，不吃缓存
        if args.json:
            print(json.dumps({"checks": checks, **extra}, indent=2, ensure_ascii=False))
            return 1 if any(c["level"] == ERR for c in checks) else 0
        return show_checks(checks, extra)

    s = status()
    if args.json:
        print(json.dumps(s, indent=2, ensure_ascii=False))
        return 0
    show_status(s)
    return 0


if __name__ == "__main__":
    sys.exit(main())
