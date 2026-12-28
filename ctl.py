#!/usr/bin/env python3
"""LibTV 本地代理的统一入口（CLI 内核；TUI 只是它的一层薄壳）。

本轮只实现**只读**的两个子命令，因为它们能立刻发现真实的失效：

    python3 ctl.py doctor     # 体检：补丁存活 / 产物与运行副本是否一致 / proxy 是否在听 /
                              #        comfy-cli background 键 / 远端 3 实例健康 / 是否有 running 任务
    python3 ctl.py status     # 现场：进程、端口、最近 attempt 台账、comfy job 台账、日志位置
    两者都支持 --json（给 TUI / CI / 以后的 build 流水线消费）

安全边界：doctor/status 不改任何东西。up/launch/build/rollback 会在下一轮加进来，
它们的规则是：绝不从 /Applications 启动、有 running 任务时拒绝 pkill shim、
绝不手动 spawn shim、绝不碰 launch_comfyui/stop_comfyui。
"""
from __future__ import annotations

import argparse
import glob
import hashlib
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor

ROOT = os.path.dirname(os.path.abspath(__file__))
VP = os.path.join(ROOT, "patch", "verify_patch.py")

APP_DIR = os.path.expanduser("~/Library/Application Support/LibTV")
MANAGED = os.path.join(APP_DIR, "local-h3")
TASKS = os.path.join(MANAGED, "state", "tasks")
VENDOR_ASAR = os.path.join(ROOT, "vendor", "app.asar.orig")
BUILD_ASAR = os.path.join(ROOT, "build", "app.asar.patched")
VENDOR_ASAR2 = "/Applications/LibTV.app/Contents/Resources/app.asar"

COMFY_CLI_HOME = os.path.expanduser(
    "~/Library/Application Support/LibTV Data/canda/data/plugins/public/comfyui/home"
    "/Library/Application Support/comfy-cli")
EXPECTED_BACKGROUND = ("10.203.3.52", 8000)
UPSTREAMS = [("10.203.3.52", p) for p in (8000, 8001, 8002)]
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


def task_rows(limit: int = 6) -> list[dict]:
    rows = []
    for p in glob.glob(os.path.join(TASKS, "*.json")):
        try:
            d = json.load(open(p))
        except Exception:                                      # noqa: BLE001
            continue
        rows.append({"attemptId": d.get("attemptId"), "ordinal": d.get("ordinal"),
                     "phase": d.get("phase"), "terminalReason": d.get("terminalReason"),
                     "runtimeGeneration": d.get("runtimeGeneration"),
                     "progress": d.get("lastProgressPercent"),
                     "stage": d.get("lastProgressStage"),
                     "delivered": bool(d.get("deliveredAtMs")),
                     "createdAtMs": d.get("createdAtMs")})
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
    return got == EXPECTED_BACKGROUND, f"background = {got[0]}:{got[1]}"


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


def doctor() -> tuple[list[dict], dict]:
    checks: list[dict] = []

    def add(name: str, level: str, detail: str, hint: str = ""):
        checks.append({"name": name, "level": level, "detail": detail, "hint": hint})

    bs = bundles()
    active = next((b for b in bs if b["pids"]), None) or (bs[0] if bs else None)
    labels = {BUILD_ASAR: "仓库产物 build/app.asar.patched", VENDOR_ASAR2: "已安装原版 /Applications"}
    for b in bs:
        labels[b["asar"]] = f"副本 {os.path.basename(b['path'])}" + ("（正在跑）" if b["pids"] else "")

    ar = anchors_report([b["asar"] for b in bs] + [BUILD_ASAR, VENDOR_ASAR2])
    if "targets" not in ar:
        add("补丁锚点", ERR, f"verify_patch 无法运行：{ar.get('error')}")
    else:
        for target, blob in ar["targets"].items():
            st = blob["anchors"]
            bad = [k for k, v in st.items() if v in ("DRIFT", "AMBIGUOUS", "MISSING-FILE")]
            patched = sum(1 for v in st.values() if v == "PATCHED")
            name = labels.get(target, target)
            if bad:
                add(f"补丁锚点 :: {name}", ERR, f"漂移 {bad}",
                    "改 patch/patch_asar.py 的锚点（DESIGN.md §6）")
            elif patched == 0:
                add(f"补丁锚点 :: {name}", INFO, "全部为原版形态（这里本就不该有补丁）")
            else:
                add(f"补丁锚点 :: {name}", INFO, f"{len(st)} 项判定，其中 PATCHED={patched}")

    if not bs:
        add("补丁副本", ERR, "/tmp 下没有 LibTV-*.app 副本", "./patch/build.sh --seed-bundle")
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
        add("运行副本", ERR, "没有可用的 /tmp/LibTV-*.app", "./patch/build.sh --seed-bundle（/tmp 里的副本会被清理）")
    elif a != b:
        add("产物 == 运行副本", WARN, f"sha 不同：build …{a[:8]} / 运行 …{b[:8]}",
            "./patch/build.sh --deploy 覆盖（运行副本里可能有手工探针，会一并冲掉）")
    else:
        add("产物 == 运行副本", OK, a[:16])

    v1, v2 = sha(VENDOR_ASAR), sha(VENDOR_ASAR2)
    if v1 and v2 and v1 != v2:
        add("vendor 基线 == 已安装原版", ERR, "LibTV 已自动更新，vendor/app.asar.orig 过期",
            "先刷新 vendor 备份再重跑 build.sh，然后 python3 patch/verify_patch.py --record")
    else:
        add("vendor 基线 == 已安装原版", OK if v1 == v2 else WARN, (v1 or "")[:16])

    exe_missing = [b for b in bs if not os.path.isfile(os.path.join(b["path"], "Contents/MacOS/LibTV Desktop"))]
    if exe_missing:
        add("副本可执行", ERR, "、".join(os.path.basename(b["path"]) for b in exe_missing) + " 缺主程序二进制",
            "./patch/build.sh --seed-bundle 重建")

    shim_label = [v for blob in (ar.get("targets") or {}).values()
                  for k, v in blob["anchors"].items() if k.startswith("受管 python.exe")]
    if shim_label:
        bad = [s for s in shim_label if s != "OK"]
        add("受管 shim == runtime/shim.py", ERR if bad else OK,
            "部署副本与工作区一致" if not bad else f"部署副本过期 {set(bad)}",
            "按 DESIGN.md §8.2 重新部署（有 running 任务时别 pkill）" if bad else "")

    alive = [p for p in LISTEN_PORTS if port_open(p)]
    if len(alive) == len(LISTEN_PORTS):
        add("通路 2 转发器", OK, f"127.0.0.1:{alive} 全部在听（models 族可用）")
    elif alive:
        add("通路 2 转发器", WARN, f"只有 {alive} 在听，缺 {sorted(set(LISTEN_PORTS) - set(alive))}",
            "重启：python3 runtime/proxy.py --multi")
    else:
        add("通路 2 转发器", WARN, "8188/8189/8190 都没在听",
            "python3 runtime/proxy.py --multi（否则 comfy-cli 的 models 族全部失败）")

    ok, detail = background_key()
    add("comfy-cli background 键", OK if ok else ERR, detail,
        "" if ok else f"应为 background = ({EXPECTED_BACKGROUND[0]}, {EXPECTED_BACKGROUND[1]}, 1)")

    with ThreadPoolExecutor(max_workers=3) as ex:
        ups = list(ex.map(lambda hp: system_stats(*hp), UPSTREAMS))
    for u in ups:
        if u["up"]:
            free = min((g["vram_free_gb"] for g in u["gpus"]), default=0.0)
            tight = free < 10.0
            add(f"远端 {u['port']}", WARN if tight else OK,
                f"{u['version']} · {gpu_line(u)}",
                "显存吃紧：两条通路同时提交会互相排队（3 张 4090）" if tight else "")
        else:
            add(f"远端 {u['port']}", ERR, u["error"], "集群/端口不通；别用 launch_comfyui 去'修'")

    rows = task_rows(limit=200)
    running = [r for r in rows if (r.get("phase") or "") not in TERMINAL]
    add("正在生成的任务", INFO if running else OK,
        f"{len(running)} 个 running / 共 {len(rows)} 个 attempt",
        "有 running 时不要 pkill shim，也不要 --deploy/重部署" if running else "")

    return checks, {"upstreams": ups, "recent": rows[:6], "running": running}


def status() -> dict:
    bs = bundles()
    procs = {
        "LibTV(补丁副本)": pgrep(r"/private/tmp/LibTV-[^/]+\.app/Contents/MacOS/LibTV"),
        "shim(主程序子进程)": pgrep("python_embeded/python.exe"),
        "proxy.py": pgrep("runtime/proxy.py"),
    }
    ports = {p: listening_pids(p) for p in LISTEN_PORTS}
    rows = task_rows()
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
                         glob.glob(os.path.join(APP_DIR, "logs", "*.log")) + ["/tmp/h3_shim.log"]]
            if os.path.isfile(f)}
    with ThreadPoolExecutor(max_workers=3) as ex:
        ups = list(ex.map(lambda hp: system_stats(*hp), UPSTREAMS))
    return {"procs": procs, "bundles": bs, "ports": ports, "attempts": rows,
            "comfy_jobs": jobs, "logs": logs, "upstreams": ups}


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
    print("远端")
    for u in s["upstreams"]:
        print(f"  {u['port']:5d} " + (f"{u['version']} · {gpu_line(u)}" if u["up"] else f"DOWN {u['error']}"))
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


def main() -> int:
    ap = argparse.ArgumentParser(prog="ctl", description="LibTV 本地代理统一入口（当前为只读体检）")
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name, help_txt in [("doctor", "体检：补丁 / 产物一致性 / proxy / 远端 / 台账"),
                           ("status", "现场：进程 / 端口 / 任务 / 日志")]:
        p = sub.add_parser(name, help=help_txt)
        p.add_argument("--json", action="store_true")
    args = ap.parse_args()

    if args.cmd == "doctor":
        checks, extra = doctor()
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
