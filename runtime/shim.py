#!/usr/bin/env python3
"""
LibTV local-H3 Guardian shim.

伪装成 LibTV 私有 ComfyUI fork：
  1. 从 stdin 读取 56 字节 bootstrap: "H3B1" + u32BE generation + 16B instance + 32B secret
  2. 在 127.0.0.1 随机端口起 HTTP/WS 反代，上游为 LAN 集群 (默认 10.203.3.52:8000)
  3. 向 fd 3 写签名 attestation: [u32BE len=payload+32][JSON payload][32B HMAC]，然后 close(3) 触发 EOF
  4. 应答 GET /.libtv/h3/challenge（conn proof），改写 GET /system_stats 过 qu() 校验
  5. 其余请求（含 /ws WebSocket 隧道）原样转发；X-LibTV-H3-* 签名头对上游剥离
  6. /history 响应前把远端产物回写到 --output-directory，主进程只认受管目录里的本地文件

上游端口不能靠环境变量指定（主进程 spawn 时会清洗环境），改读 local-h3/shim-upstream.json；
内外网（局域网口 / 公网口）档案读 local-h3/upstream-profile.json，由 `ctl upstream` 写。

协议细节全部来自 app.asar 逆向（见 RESEARCH.md §4.6）。
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import http.client
import json
import os
import socket
import struct
import sys
import tempfile
import threading
import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

UPSTREAM_HOST = os.environ.get("H3_SHIM_UPSTREAM", "10.203.3.52")
UPSTREAM_PORT = int(os.environ.get("H3_SHIM_UPSTREAM_PORT", "8000"))
# 主进程 spawn 时会清洗环境变量，指定实例改用 sidecar：local-h3/shim-upstream.json
UPSTREAM_CONFIG = os.path.expanduser("~/Library/Application Support/LibTV/local-h3/shim-upstream.json")
# 集群的其余成员。UPSTREAM_HOST/PORT 恒为「主选」——测试和旧版单值 sidecar 只改这两个
# 全局量就能生效，不必知道集群的存在（EXTRA_UPSTREAMS 为空 = 改动前的单上游行为）。
EXTRA_UPSTREAMS = []            # [(host, port), …]
UPSTREAM_POLICY = "vram_free"   # vram_free | fixed（fixed = 只用主选，不探测）
# 生产 spawn 既没有 sidecar 也没有环境变量（主进程清洗环境），靠内置集群把三张 4090 都用起来
DEFAULT_PORTS = (8000, 8001, 8002)
DEFAULT_CLUSTER = [("10.203.3.52", p) for p in DEFAULT_PORTS]
# 内外网档案：同一批 4090 在局域网口与公网口上是同一实例（DESIGN §8.3），换口只是换 host。
# 档案是三条线共用的唯一事实源 —— proxy.py 与 design_proxy.py 都 import shim，读同一份，
# 否则「切了外网」会出现通路 1 走公网、通路 2 还在局域网的半刀切状态。
PROFILE_CONFIG = os.environ.get("H3_UPSTREAM_PROFILE_FILE") or os.path.join(
    os.path.dirname(UPSTREAM_CONFIG), "upstream-profile.json")
UPSTREAM_PROFILES = {"lan": "10.203.3.52", "wan": "121.17.49.99"}
DEFAULT_PROFILE = "lan"          # 公网口 = 无认证 ComfyUI 直接暴露，默认必须留在局域网
UPSTREAM_PROFILE = DEFAULT_PROFILE   # 启动时解析出的档案名，只为事件与 ctl 展示用
# 亲和表 + BACKFILLED 的落盘处（§11.1/§11.2）：shim 重启后仍能取到产物。
# 测试用 H3_ROUTE_FILE 指到临时目录，别把回归状态写进受管目录。
ROUTE_FILE = os.environ.get("H3_ROUTE_FILE") or os.path.join(
    os.path.dirname(UPSTREAM_CONFIG), "shim-routes.json")
# /object_info 实测可拖慢 spawn 二十多秒；节点名按集群指纹缓存，测试用 H3_NODES_FILE 隔离。
NODES_FILE = os.environ.get("H3_NODES_FILE") or os.path.join(
    os.path.dirname(UPSTREAM_CONFIG), "shim-nodes.json")
NODES_TTL = 24 * 3600
NODES_CACHE_VERSION = 1
PROBE_TTL = 2.0                 # 没有它，LibTV 每次 history 轮询都会变成三路 /queue + /system_stats
STICKY_MAX_QUEUE = 1            # 同流同卡的逃生阀：那台已排到这个数就不再粘（权重热 ≠ 值得排队）

OUTPUTS_DIR = None          # 来自 --output-directory
H3_DEBUG_DIR = None         # 默认不落 prompt/history；只能由 sidecar 的 debug_dir 显式打开
BACKFILLED = set()          # (subfolder, filename) 已回写，避免重复拉取

FORK_ID = "comfy-v0.36.0-libtv-h3-v1"
UPSTREAM_VERSION = "0.36.0"

DF = b"libtv:h3:report-v1\0"   # attestation 域分隔
WU = b"libtv:h3:conn-v1\0"     # challenge proof 域分隔

SESSION = None  # dict(generation, instance, secret)

# ---- 事件日志 -------------------------------------------------------------
# 字段刻意对齐主进程 main.log（它本来就是 JSONL：ts/seq/lvl/src/scope/msg/sid/pid/data），
# 这样 TUI 与人/AI 只需要一套解析。shim 必须是单文件（受管 python.exe = shebang + 本文件全文），
# 所以格式定义住在这里；proxy.py 用 `from shim import ev` 复用，避免两处漂移。
# 默认落在主进程同一个 logs 目录（合流 tail 只看一处）；测试用 H3_LOG_DIR 指到临时目录，
# 别把回归事件混进生产日志。主进程 spawn 时会清洗环境变量，所以默认值必须是真实路径。
LOG_DIR = os.environ.get("H3_LOG_DIR") or os.path.expanduser("~/Library/Application Support/LibTV/logs")
LOG_PATH = os.path.join(LOG_DIR, "h3-shim.log")        # 结构化事件流（JSONL）
ERR_PATH = os.path.join(LOG_DIR, "h3-shim.err.log")    # traceback / stderr 兜底，非 JSON
LOG_ROTATE = 5 * 2 ** 20                               # 与主进程同量级
LOG_SRC = "shim"
SID = os.urandom(4).hex()
_seq = 0
_log_lock = threading.Lock()
# 归一化到底改了什么 —— 「补丁在起作用」的直接证据
NORM = {}
STATS = {"requests": 0, "prompts": 0, "uploads": 0, "history_polls": 0, "backfilled": 0,
         "upstream_errors": 0, "challenges": 0, "system_stats": 0,
         "last_path": None, "last_status": None, "last_prompt_id": None}


def _ts() -> str:
    t = time.time()
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(t)) + f".{int(t * 1000) % 1000:03d}Z"


def _emit(path: str, src: str, scope: str, msg: str, data, lvl: str) -> None:
    """一行一事件。日志本身出错绝不能影响协议。"""
    global _seq
    with _log_lock:
        _seq += 1
        line = json.dumps({"ts": _ts(), "seq": _seq, "lvl": lvl, "src": src, "scope": scope,
                           "msg": msg, "sid": SID, "pid": os.getpid(), "data": data or {}},
                          ensure_ascii=False) + "\n"
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            try:
                if os.path.getsize(path) > LOG_ROTATE:
                    os.replace(path, path[:-4] + ".1.log")
            except OSError:
                pass
            with open(path, "a", encoding="utf-8") as fh:
                fh.write(line)
        except OSError as exc:
            try:
                sys.stderr.write(f"[{src}] event log unavailable: {exc}\n")
            except Exception:
                pass


def ev(msg: str, data=None, lvl: str = "info") -> None:
    _emit(LOG_PATH, LOG_SRC, "local.h3.shim", msg, data, lvl)


def make_emitter(path: str, src: str, scope: str):
    """让别的进程复用同一套事件格式 —— 格式只能有一份，否则 TUI/AI 要写两套解析。"""
    def emit(msg: str, data=None, lvl: str = "info") -> None:
        _emit(path, src, scope, msg, data, lvl)
    return emit


def _path_class(p: str) -> str:
    if p == "/prompt":
        return "prompt"
    if p.startswith("/history"):
        return "history"
    if p.startswith("/upload"):
        return "upload"
    if p.startswith("/.libtv/h3/"):
        return "guardian"
    if p.startswith("/ws"):
        return "ws"
    return p.strip("/").split("/")[0] or "root"


def heartbeat(interval: float = 30.0) -> None:
    """没有心跳，「空闲」和「死了」在 TUI 上就永远分不清。"""
    while True:
        time.sleep(interval)
        ev("heartbeat", dict(STATS, norm=NORM or None,
                             cluster=[_key(u) for u in cluster()], policy=UPSTREAM_POLICY))


def u32be(n: int) -> bytes:
    return struct.pack(">I", n)


def hmac_hex(key: bytes, parts) -> str:
    m = hmac.new(key, b"", hashlib.sha256)
    for p in parts:
        m.update(p)
    return m.hexdigest()


def canonical_json(obj: dict) -> bytes:
    # 复刻 ff(): JSON.stringify + 非 ASCII 转义；ensure_ascii=True 等价
    return json.dumps(obj, ensure_ascii=True, separators=(",", ":")).encode("ascii")


def build_attestation(port: int, nodes: list, model_paths_sha256: str) -> bytes:
    s = SESSION
    payload_obj = {
        # 键必须按 uf 排序: fork_id,generation,instance,model_paths_sha256,nodes,port,upstream_version,version
        "fork_id": FORK_ID,
        "generation": s["generation"],
        "instance": s["instance"].hex(),
        "model_paths_sha256": model_paths_sha256,
        "nodes": sorted(nodes),
        "port": port,
        "upstream_version": UPSTREAM_VERSION,
        "version": 1,
    }
    payload = canonical_json(payload_obj)
    mac = hmac.new(s["secret"], DF + payload, hashlib.sha256).digest()
    # hf(): e.length === 4 + r，r 覆盖 payload+HMAC（不是仅 payload）
    return u32be(len(payload) + len(mac)) + payload + mac


def read_bootstrap() -> dict:
    data = b""
    while len(data) < 56:
        chunk = sys.stdin.buffer.read(56 - len(data))
        if not chunk:
            raise SystemExit("stdin closed before full bootstrap")
        data += chunk
    magic, generation, instance, secret = data[:4], struct.unpack(">I", data[4:8])[0], data[8:24], data[24:56]
    if magic != b"H3B1":
        raise SystemExit(f"bad bootstrap magic {magic!r}")
    return {"generation": generation, "instance": instance, "secret": secret}


REQUIRED_NODES = (
    "BasicGuider", "BasicScheduler", "CLIPLoader", "ComfyMathExpression",
    "ComfySwitchNode", "CreateVideo", "GetImageSize", "GetVideoComponents",
    "ImageScaleToTotalPixels", "KSamplerSelect", "LoadAudio", "LoadImage",
    "LoadVideo", "LoraLoaderModelOnly", "MiniMaxH3ImageToVideo",
    "MiniMaxH3ReferenceToVideo", "PrimitiveBoolean", "PrimitiveFloat",
    "PrimitiveInt", "PrimitiveStringMultiline", "RandomNoise",
    "ResolutionSelector", "SamplerCustomAdvanced", "SaveVideo", "UNETLoader",
    "VAEDecode", "VAEDecodeAudio", "VAELoader",
)
NODES_SOURCE = "unknown"


def _normalize_nodes(raw) -> list | None:
    if not isinstance(raw, list) or not raw:
        return None
    if any(not isinstance(n, str) or not n or len(n.encode("utf-8")) > 256 for n in raw):
        return None
    # 即使旧缓存或远端漏了新必需节点，attestation 也不能缺 requiredNodes。
    return sorted(set(raw) | set(REQUIRED_NODES))


def _nodes_fingerprint() -> str:
    # 节点集属于整个集群；成员顺序变化不应让缓存失效，换集群/端口则必须失效。
    upstreams = sorted(_key(u) for u in cluster())
    return hashlib.sha256(canonical_json({"upstreams": upstreams})).hexdigest()


def _read_nodes_cache(fingerprint: str):
    try:
        with open(NODES_FILE, "r", encoding="utf-8") as fh:
            raw = json.load(fh)
    except FileNotFoundError:
        return None
    except Exception as exc:
        ev("nodes.cache_invalid", {"path": NODES_FILE, "err": str(exc)}, "warn")
        return None
    if not isinstance(raw, dict) or raw.get("version") != NODES_CACHE_VERSION:
        ev("nodes.cache_invalid", {"path": NODES_FILE, "reason": "schema"}, "warn")
        return None
    if raw.get("fingerprint") != fingerprint:
        ev("nodes.cache_invalid", {"path": NODES_FILE, "reason": "fingerprint"}, "info")
        return None
    fetched_at = raw.get("fetched_at")
    if (not isinstance(fetched_at, (int, float)) or isinstance(fetched_at, bool)
            or fetched_at < 0):
        ev("nodes.cache_invalid", {"path": NODES_FILE, "reason": "fetched_at"}, "warn")
        return None
    nodes = _normalize_nodes(raw.get("nodes"))
    if nodes is None:
        ev("nodes.cache_invalid", {"path": NODES_FILE, "reason": "nodes"}, "warn")
        return None
    return nodes, time.time() - float(fetched_at)


def _save_nodes_cache(nodes: list, fingerprint: str) -> None:
    raw = {"version": NODES_CACHE_VERSION, "fingerprint": fingerprint,
           "fetched_at": time.time(), "nodes": nodes}
    try:
        d = os.path.dirname(NODES_FILE)
        os.makedirs(d, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=".shim-nodes-", dir=d)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(raw, fh, ensure_ascii=True, separators=(",", ":"))
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, NODES_FILE)
    except OSError as exc:
        ev("nodes.cache_write_error", {"path": NODES_FILE, "err": str(exc)}, "warn")


def _fetch_remote_nodes():
    # 三张卡的节点集相同（同一份 ComfyUI），逐个试到第一个能答的。
    last_err = None
    for u in cluster():
        conn = None
        try:
            conn = http.client.HTTPConnection(u[0], u[1], timeout=15)
            conn.request("GET", "/object_info")
            resp = conn.getresponse()
            body = resp.read()
            if resp.status != 200:
                raise RuntimeError(f"HTTP {resp.status}")
            raw = json.loads(body)
            if not isinstance(raw, dict):
                raise ValueError("object_info is not an object")
            nodes = _normalize_nodes(list(raw.keys()))
            if nodes is None:
                raise ValueError("object_info contains invalid node names")
            return nodes, None
        except Exception as exc:
            last_err = f"{_key(u)}: {exc}"
        finally:
            if conn is not None:
                conn.close()
    return None, last_err


def fetch_nodes() -> list:
    global NODES_SOURCE
    fingerprint = _nodes_fingerprint()
    cached = _read_nodes_cache(fingerprint)
    if cached is not None and 0 <= cached[1] <= NODES_TTL:
        nodes, age = cached
        NODES_SOURCE = "cache"
        ev("nodes.cache_hit", {"count": len(nodes), "age_s": round(age, 1),
                               "ttl_s": NODES_TTL})
        return nodes

    nodes, last_err = _fetch_remote_nodes()
    if nodes is not None:
        _save_nodes_cache(nodes, fingerprint)
        NODES_SOURCE = "upstream"
        return nodes

    if last_err:
        ev("object_info.failed", {"err": last_err}, "warn")
    if cached is not None and cached[1] >= 0:
        # 仅同集群的缓存允许 stale-if-error；指纹不符的节点集不能拿到新集群上冒充。
        NODES_SOURCE = "stale-cache"
        ev("nodes.cache_stale", {"count": len(cached[0]), "age_s": round(cached[1], 1)}, "warn")
        return cached[0]

    # 最后防线：报告 catalog requiredNodes（升序）。
    NODES_SOURCE = "required-fallback"
    return sorted(REQUIRED_NODES)


def rewrite_system_stats(body: bytes) -> bytes:
    d = json.loads(body)
    sysd = d.setdefault("system", {})
    sysd["os"] = "win32"
    sysd["embedded_python"] = True
    sysd["pytorch_version"] = "2.13.0+cu130"
    devs = d.get("devices") or []
    if not devs or devs[0].get("type") != "cuda":
        d["devices"] = [{"type": "cuda", "name": "cuda:0 NVIDIA GeForce RTX 4090 : cudaMallocAsync",
                         "index": 0, "vram_total": 24 * 1024**3, "vram_free": 20 * 1024**3}]
    return json.dumps(d).encode("utf-8")


SIGNED_HEADERS = {
    "x-libtv-h3-version", "x-libtv-h3-generation", "x-libtv-h3-timestamp",
    "x-libtv-h3-nonce", "x-libtv-h3-mac", "x-libtv-h3-challenge-nonce",
}


def read_profile_hosts(path: str = "") -> tuple[str, dict[str, str], list[int]]:
    """内外网档案 → (偏好链路名, {链路名: host}, 实例端口表)。

    10.203.3.52 / 121.17.49.99 是同一批 3 个实例的两条物理链路入口，业务上不区分；
    profile 只表示「优先试哪条」，运行时由 resolve_cluster() 按实例可达性自动回退。
    缺档案 / 读坏 / 未知 profile 一律回落内置默认链路，但要发事件。
    """
    path = path or PROFILE_CONFIG
    hosts, ports = dict(UPSTREAM_PROFILES), list(DEFAULT_PORTS)
    try:
        with open(path, "r", encoding="utf-8") as fh:
            cfg = json.load(fh)
    except FileNotFoundError:
        return DEFAULT_PROFILE, hosts, ports
    except Exception as exc:                                       # noqa: BLE001
        ev("upstream_profile.error", {"path": path, "err": str(exc)}, "warn")
        return DEFAULT_PROFILE, hosts, ports
    if not isinstance(cfg, dict):
        ev("upstream_profile.error", {"path": path, "err": "顶层必须是对象"}, "warn")
        return DEFAULT_PROFILE, hosts, ports
    raw_hosts = cfg.get("hosts")
    if isinstance(raw_hosts, dict):
        for k, v in raw_hosts.items():
            if isinstance(v, str) and v:
                hosts[str(k)] = v
    raw_ports = cfg.get("ports")
    if isinstance(raw_ports, list) and raw_ports:
        try:
            ports = [int(p) for p in raw_ports]
        except (TypeError, ValueError):
            ev("upstream_profile.error", {"path": path, "field": "ports",
                                          "err": "必须是 host:port 里的整数端口"}, "warn")
    name = str(cfg.get("profile") or DEFAULT_PROFILE)
    if name not in hosts:
        ev("upstream_profile.error", {"path": path, "field": "profile",
                                      "err": f"{name} 不在 hosts（可用：{'/'.join(sorted(hosts))}）"},
           "warn")
        name = DEFAULT_PROFILE
    return name, hosts, ports


def read_upstream_profile(path: str = "") -> tuple[str, list[tuple[str, int]]]:
    """档案里的偏好链路 + [(host, port), …]（不探测，纯解析；兼容旧调用方）。"""
    name, hosts, ports = read_profile_hosts(path)
    return name, [(hosts[name], p) for p in ports]


def upstream_cluster() -> tuple[str, list[tuple[str, int]]]:
    """三条线统一的上游集群：档案名 + [(host, port), …]（显式 --upstream 的一方自己覆盖）。"""
    return read_upstream_profile()


LINK_TTL = 5.0
_LINK_CACHE: dict = {"key": None, "ts": 0.0, "cluster": [], "chosen": {}}
AUTO_LINK = False   # _apply_upstream_config 在「非钉死」生产形态下打开


def _link_reachable(host: str, port: int, timeout: float = 0.8) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def resolve_cluster(force: bool = False, timeout: float = 0.8) -> list[tuple[str, int]]:
    """按实例自动选链路：每个端口在档案的两条入口里挑当前可达的那条。

    两条入口到的是同一批实例，区别只是物理链路（VPN / 公网）；不因 VPN 断连而手切档案。
    缓存 LINK_TTL 并对「已在用」的链路做滞回，避免每次选路拨号或频繁抖动。
    两条链路都不通时回落偏好链路，让上层照常报 unreachable，不悄悄换实例。
    """
    name, hosts, ports = read_profile_hosts()
    order = [name] + [k for k in sorted(hosts) if k != name]
    candidates = list(dict.fromkeys(hosts[k] for k in order if k in hosts))
    if not candidates:
        return [(UPSTREAM_HOST, p) for p in ports]
    key = (name, tuple(candidates), tuple(ports))
    now = time.time()
    chosen = {} if (_LINK_CACHE["key"] and _LINK_CACHE["key"][0] != name) \
        else _LINK_CACHE["chosen"]   # 偏好链路被显式改过：别让旧滞回压过新偏好
    if (not force and _LINK_CACHE["key"] == key
            and now - _LINK_CACHE["ts"] < LINK_TTL):
        return list(_LINK_CACHE["cluster"])

    def pick(p: int) -> tuple[str, int]:
        prev = chosen.get(p)
        ordered = ([prev] if prev in candidates else []) + [h for h in candidates if h != prev]
        for h in ordered:
            if _link_reachable(h, p, timeout):
                return h, p
        return candidates[0], p

    with ThreadPoolExecutor(max_workers=max(1, min(8, len(ports) * len(candidates)))) as ex:
        out = list(ex.map(pick, ports))
    _LINK_CACHE.update(key=key, ts=now, cluster=out,
                       chosen={p: h for h, p in out})
    return list(out)


def _apply_upstream_config():
    """上游集合：sidecar > 环境变量 > 内置集群。

    sidecar 两种形态都吃：
      旧 {"host":…,"port":…}            → 钉死单实例（policy 自动 fixed）
      新 {"upstreams":[{host,port},…],
          "policy":"vram_free"|"fixed"} → 集群
    显式给了 H3_SHIM_UPSTREAM[_PORT] 也视为「钉死单实例」——测试与被隧道进去的单机就靠这个。
    都没有时按内外网档案（upstream-profile.json，ctl upstream 写）取集群，缺档案 = 内置局域网口。
    """
    global UPSTREAM_HOST, UPSTREAM_PORT, EXTRA_UPSTREAMS, UPSTREAM_POLICY, H3_DEBUG_DIR
    global UPSTREAM_PROFILE, AUTO_LINK
    pinned = bool(os.environ.get("H3_SHIM_UPSTREAM") or os.environ.get("H3_SHIM_UPSTREAM_PORT"))
    AUTO_LINK = False
    H3_DEBUG_DIR = None
    cfg = None
    try:
        with open(UPSTREAM_CONFIG, "r", encoding="utf-8") as fh:
            cfg = json.load(fh)
    except FileNotFoundError:
        cfg = None
    except Exception as e:
        ev("upstream_config.error", {"path": UPSTREAM_CONFIG, "err": str(e)}, "warn")
    if isinstance(cfg, dict):
        debug_dir = cfg.get("debug_dir")
        if isinstance(debug_dir, str) and debug_dir:
            H3_DEBUG_DIR = os.path.expanduser(debug_dir)
        elif debug_dir is not None:
            ev("upstream_config.error", {"path": UPSTREAM_CONFIG, "field": "debug_dir",
                                        "err": "必须是 null 或非空字符串；本次按关闭处理"}, "warn")
        ups = cfg.get("upstreams")
        if isinstance(ups, list) and ups:
            EXTRA_UPSTREAMS = []
            for i, item in enumerate(ups):
                try:
                    h, p = str(item["host"]), int(item["port"])
                except Exception:
                    ev("upstream_config.error", {"path": UPSTREAM_CONFIG, "entry": item}, "warn")
                    continue
                if i == 0:
                    UPSTREAM_HOST, UPSTREAM_PORT = h, p
                elif (h, p) != (UPSTREAM_HOST, UPSTREAM_PORT):
                    EXTRA_UPSTREAMS.append((h, p))
            UPSTREAM_POLICY = str(cfg.get("policy") or "vram_free")
            UPSTREAM_PROFILE = "pinned"
            return
        UPSTREAM_HOST = str(cfg.get("host") or UPSTREAM_HOST)
        UPSTREAM_PORT = int(cfg.get("port") or UPSTREAM_PORT)
        EXTRA_UPSTREAMS = []
        UPSTREAM_POLICY = "fixed"
        UPSTREAM_PROFILE = "pinned"
        return
    if pinned:
        EXTRA_UPSTREAMS = []
        UPSTREAM_POLICY = "fixed"
        UPSTREAM_PROFILE = "pinned"
        return
    # 生产形态：主进程清洗了环境，也没有 sidecar → 档案偏好链路 + 按实例自动回退
    UPSTREAM_PROFILE, cluster = upstream_cluster()
    cluster = resolve_cluster()
    UPSTREAM_HOST, UPSTREAM_PORT = cluster[0]
    EXTRA_UPSTREAMS = list(cluster[1:])
    UPSTREAM_POLICY = os.environ.get("H3_SHIM_UPSTREAM_POLICY", "vram_free")
    AUTO_LINK = True


# ---- 集群选路与实例亲和（DESIGN §11.1）------------------------------------
# 只决定「这次请求发到哪个实例」：不改 graph、不改产物名、不注册节点，
# 所以 attestation / graphDigest / 完成凭证链完全不受影响。
# 探测只读 GET /queue 与 GET /system_stats —— 绝不 POST launch_comfyui / stop_comfyui。

def _key(u) -> str:
    return f"{u[0]}:{u[1]}"


def cluster() -> list:
    """当前集群：双链路自动模式下按实例可达链路解析，钉死/测试形态仍用静态主选+其余。"""
    if AUTO_LINK:
        return resolve_cluster()
    return [(UPSTREAM_HOST, UPSTREAM_PORT)] + [tuple(u) for u in EXTRA_UPSTREAMS]


# 亲和表：prompt_id / client_id / 产物坐标 / 输入素材在哪个实例上 → 实例
_state_lock = threading.RLock()
STATE = {"prompts": {}, "clients": {}, "artifacts": {}, "assets": {}, "graphs": {},
         "last_sig": "", "backfilled": []}


def _in_cluster(k: str):
    for u in cluster():
        if _key(u) == k:
            return u
    return None


def _lookup(table: str, k: str):
    with _state_lock:
        u = _in_cluster(STATE[table].get(k))
    if u is None:
        with _state_lock:
            STATE[table].pop(k, None)
    return u


def _bind(table: str, k: str, u) -> None:
    if not k or u is None:
        return
    with _state_lock:
        STATE[table][k] = _key(u)
    _save_state()


def find_prompt(prompt_id: str):
    return _lookup("prompts", prompt_id)


def find_client(client_id: str):
    return _lookup("clients", client_id)


def find_artifact(subfolder: str, filename: str):
    return _lookup("artifacts", f"{subfolder}/{filename}")


def bind_prompt(prompt_id: str, u) -> None:
    _bind("prompts", prompt_id, u)


def bind_client(client_id: str, u) -> None:
    _bind("clients", client_id, u)


def bind_artifact(subfolder: str, filename: str, u) -> None:
    _bind("artifacts", f"{subfolder}/{filename}", u)


def find_graph(fp: str):
    return _lookup("graphs", fp) if fp else None


def bind_graph(fp: str, u) -> None:
    _bind("graphs", fp, u)


def note_asset(filename: str, u) -> None:
    """记下「这个实例上确实有叫这个名字的输入素材」。
    ComfyUI 撞名会静默改名（name_0001.png），三实例各存各的 → 选路必须只挑持有原件的那个。"""
    if not filename or u is None:
        return
    with _state_lock:
        hosts = STATE["assets"].setdefault(filename, [])
        if _key(u) not in hosts:
            hosts.append(_key(u))
    _save_state()


def _asset_hosts(names) -> list:
    with _state_lock:
        tables = {n: list(STATE["assets"].get(n) or []) for n in names}
    return [u for u in cluster() if all(_key(u) in tables[n] for n in names if tables[n])]


def _load_state() -> None:
    """重启后亲和表与「已回写」集合必须活着，否则 /history 未命中、产物重复下载。"""
    global BACKFILLED
    try:
        with open(ROUTE_FILE, "r", encoding="utf-8") as fh:
            raw = json.load(fh)
    except FileNotFoundError:
        return
    except Exception as exc:
        ev("routes.load_error", {"path": ROUTE_FILE, "err": str(exc)}, "warn")
        return
    if isinstance(raw, dict):
        with _state_lock:
            for k in ("prompts", "clients", "artifacts", "assets", "graphs"):
                if isinstance(raw.get(k), dict):
                    STATE[k] = raw[k]
            if isinstance(raw.get("backfilled"), list):
                BACKFILLED = {tuple(x) for x in raw["backfilled"]
                              if isinstance(x, (list, tuple)) and len(x) == 2}
            if isinstance(raw.get("last_sig"), str):
                STATE["last_sig"] = raw["last_sig"]
        ev("routes.loaded", {"path": ROUTE_FILE, "prompts": len(STATE["prompts"]),
                             "clients": len(STATE["clients"]), "backfilled": len(BACKFILLED)})


def _save_state() -> None:
    """小文件 + 原子替换；按插入序剪掉最早绑定的条目，防止无限膨胀。"""
    with _state_lock:
        if not any(STATE[k] for k in ("prompts", "clients", "artifacts", "assets", "graphs")) and not BACKFILLED:
            return  # 什么都没路由过就别在受管目录里留文件（测试与纯函数调用不该污染现场）
        for table, cap in (("prompts", 500), ("clients", 64), ("artifacts", 500), ("assets", 200),
                           ("graphs", 128)):
            STATE[table] = dict(list(STATE[table].items())[-cap:])
        STATE["backfilled"] = sorted(BACKFILLED)
        blob = json.dumps(STATE, ensure_ascii=False, sort_keys=True).encode("utf-8")
    try:
        d = os.path.dirname(ROUTE_FILE)
        os.makedirs(d, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=".shim-routes-", dir=d)
        with os.fdopen(fd, "wb") as fh:
            fh.write(blob)
        os.chmod(tmp, 0o600)
        os.replace(tmp, ROUTE_FILE)
    except OSError as exc:
        ev("routes.save_error", {"path": ROUTE_FILE, "err": str(exc)}, "warn")


_probe_lock = threading.Lock()
_PROBE = {"ts": 0.0, "data": {}}


def _get_json(u, path: str, timeout: float = 4.0):
    try:
        conn = http.client.HTTPConnection(u[0], u[1], timeout=timeout)
        conn.request("GET", path)
        resp = conn.getresponse()
        body = resp.read()
        conn.close()
        return json.loads(body) if resp.status == 200 else None
    except Exception:
        return None


def _probe(force: bool = False) -> dict:
    """每个实例 {"reachable","idle","vram_free"}；并发探、带 TTL。"""
    now = time.time()
    with _probe_lock:
        if not force and now - _PROBE["ts"] < PROBE_TTL:
            return _PROBE["data"]

        def one(u):
            q = _get_json(u, "/queue")
            s = _get_json(u, "/system_stats")
            if q is None or s is None:
                return _key(u), {"reachable": False, "idle": False, "queued": 99, "vram_free": 0}
            busy = len(q.get("queue_pending") or []) + len(q.get("queue_running") or [])
            devs = s.get("devices") or []
            vram = devs[0].get("vram_free") if devs and isinstance(devs[0], dict) else 0
            return _key(u), {"reachable": True, "idle": busy == 0, "queued": busy,
                             "vram_free": int(vram or 0)}

        with ThreadPoolExecutor(max_workers=max(1, len(cluster()))) as pool:
            data = dict(pool.map(one, cluster()))
        _PROBE["ts"] = now
        _PROBE["data"] = data
        return data


def _graph_assets(obj: dict) -> list:
    """graph 里 LoadImage/LoadVideo/LoadAudio 引用的输入文件名 —— 选路时要求实例确实持有它们。"""
    graph = obj.get("prompt") if isinstance(obj, dict) else None
    if not isinstance(graph, dict):
        return []
    names = set()
    for node in graph.values():
        if not isinstance(node, dict) or node.get("class_type") not in ("LoadImage", "LoadVideo", "LoadAudio"):
            continue
        for v in (node.get("inputs") or {}).values():
            if isinstance(v, str) and "." in v:
                names.add(v)
    return sorted(names)


# 每次生成都必然不同的字段：留在指纹里就让「同一个工作流」永远认不出来。
# filename_prefix 带 attempt 命名空间（UUID），seed/control_after_generate 是每次掷的骰子。
# 「同一个工作流」的键 = 真正驻留在显存里的东西：节点类型 + 模型名。
# prompt 文本、seed、filename_prefix（带 attempt 的 UUID）都不能算 —— 那样每次签名都不同，sticky 永不命中。
_MODEL_INPUT_KEYS = ("ckpt_name", "unet_name", "vae_name", "clip_name", "lora_name",
                     "control_net_name", "model_name", "style_name", "embed_name")


def workflow_signature(obj: dict) -> str:
    """工作流签名（同流同卡的键）。签名相同 ≈ 需要加载的权重相同。"""
    graph = obj.get("prompt") if isinstance(obj, dict) else None
    if not isinstance(graph, dict) or not graph:
        return ""
    types, models = set(), set()
    for node in graph.values():
        if not isinstance(node, dict):
            continue
        if node.get("class_type"):
            types.add(str(node["class_type"]))
        for k, v in (node.get("inputs") or {}).items():
            if isinstance(v, str) and str(k).lower() in _MODEL_INPUT_KEYS:
                models.add(f"{k}={v}")
    blob = json.dumps([sorted(types), sorted(models)], separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:16]


def _last_sig() -> str:
    with _state_lock:
        return STATE.get("last_sig") or ""


def _pick(assets=(), sticky=None, soft=None, fp: str = "", reason: str = "") -> tuple:
    """vram_free：先滤掉没有输入素材的实例，再优先空闲（queue 为空），再比显存。
    fixed / 单上游：直接用主选，不产生任何探测流量。
    sticky = 这个 attempt 已经绑过的实例（history/产物在那台）→ 无条件回它。
    soft   = 同一个工作流上次跑在哪台 → 只要它没排队就回它（权重是热的，省一次冷加载）。"""
    cs = cluster()
    if len(cs) == 1 or UPSTREAM_POLICY == "fixed":
        return sticky or cs[0]
    cands = _asset_hosts(assets) or cs
    if sticky is not None and any(_key(u) == _key(sticky) for u in cands):
        return sticky
    pr = _probe()
    if soft is not None and any(_key(u) == _key(soft) for u in cands):
        info = pr.get(_key(soft)) or {}
        if info.get("reachable") and int(info.get("queued", 99)) <= STICKY_MAX_QUEUE:
            if reason:
                ev("route.selected", {"reason": "graph", "upstream": _key(soft), "sig": fp,
                                      "queued": info.get("queued"), "policy": UPSTREAM_POLICY,
                                      "candidates": {k: (v["idle"], v["vram_free"] // (1024 ** 2))
                                                     for k, v in pr.items()}})
            return soft
    live = [u for u in cands if pr.get(_key(u), {}).get("reachable")]
    if not live:
        ev("upstream.unreachable", {"reason": reason, "cluster": [_key(u) for u in cs]}, "warn")
        return cands[0]
    pool = [u for u in live if pr[_key(u)]["idle"]] or live
    best = max(pool, key=lambda u: pr[_key(u)]["vram_free"])
    if reason:
        ev("route.selected", {"reason": reason, "upstream": _key(best), "policy": UPSTREAM_POLICY,
                              "assets": list(assets) or None,
                              "candidates": {k: (v["idle"], v["vram_free"] // (1024 ** 2))
                                             for k, v in pr.items()}})
    return best



def _output_items(hist: dict):
    """从 /history 响应里取 type==output 的产物坐标。"""
    for entry in hist.values():
        if not isinstance(entry, dict):
            continue
        status = entry.get("status")
        if isinstance(status, dict) and status.get("completed") is not True:
            continue
        outputs = entry.get("outputs")
        if not isinstance(outputs, dict):
            continue
        for node_out in outputs.values():
            if not isinstance(node_out, dict):
                continue
            for kind in ("images", "videos", "gifs", "audio"):
                for item in node_out.get(kind) or []:
                    if isinstance(item, dict) and item.get("type") == "output" and item.get("filename"):
                        yield (item.get("subfolder") or "", item["filename"])


def _dump(name: str, blob: bytes):
    try:
        with open(name, "wb") as fh:
            fh.write(blob)
    except OSError:
        pass


def _normalize_history(data: bytes) -> bytes:
    """主进程用严格键集校验产物项（Te 要求恰为 filename/subfolder/type），
    原生 ComfyUI 会多带 id/metadata，这里裁掉以对齐 fork 的契约。"""
    try:
        hist = json.loads(data.decode("utf-8"))
    except Exception:
        return data
    if not isinstance(hist, dict):
        return data
    changed = False
    dropped = set()
    for entry in hist.values():
        outputs = entry.get("outputs") if isinstance(entry, dict) else None
        if not isinstance(outputs, dict):
            continue
        for node_out in outputs.values():
            if not isinstance(node_out, dict):
                continue
            for kind in ("images", "videos", "gifs", "audio"):
                items = node_out.get(kind)
                if not isinstance(items, list):
                    continue
                for idx, item in enumerate(items):
                    if not isinstance(item, dict):
                        continue
                    keep = {k: item[k] for k in ("filename", "subfolder", "type") if k in item}
                    if len(keep) == 3 and set(item) != set(keep):
                        dropped |= set(item) - set(keep)
                        items[idx] = keep
                        changed = True
    if changed:
        NORM["history_dropped_keys"] = sorted(dropped)
    return json.dumps(hist).encode("utf-8") if changed else data


UPLOAD_ASSET_KEYS = ("id", "name", "asset_hash", "size", "mime_type", "tags")


def _normalize_upload(data: bytes) -> bytes:
    """上传校验（es/Qt 系）要求顶层键恰为 name/subfolder/type，可带 asset，
    且 asset 键集恰为 id/name/asset_hash/size/mime_type/tags。
    原生 ComfyUI 0.49 多返回 asset.preview_url → 必须裁掉，否则提交即失败。"""
    try:
        obj = json.loads(data.decode("utf-8"))
    except Exception:
        return data
    if not isinstance(obj, dict):
        return data
    keep = {k: obj[k] for k in ("name", "subfolder", "type", "asset") if k in obj}
    asset = keep.get("asset")
    NORM["upload_dropped_keys"] = sorted(set(obj) - set(keep))
    if isinstance(asset, dict):
        akeep = {k: asset[k] for k in UPLOAD_ASSET_KEYS if k in asset}
        keep["asset"] = akeep if len(akeep) == len(UPLOAD_ASSET_KEYS) else None
        NORM["upload_asset_dropped"] = sorted(set(asset) - set(akeep)) or ["<asset 不完整，整体丢弃>"]
        if keep["asset"] is None:
            keep.pop("asset")     # asset 是可选字段，残缺时宁可不给
    return json.dumps(keep).encode("utf-8") if keep != obj else data


_backfill_lock = threading.Lock()
_backfill_guards = {}     # 命名空间目录 → Lock；ThreadingHTTPServer 下并发写同一目录会破坏
                          # 「目录内恰好 1 个文件」和 os.replace 的原子性（§11.2）


def _guard(target_dir: str):
    with _backfill_lock:
        return _backfill_guards.setdefault(target_dir, threading.Lock())


VIEW_CHUNK = 1024 * 1024


def _cleanup_tmp(tmp) -> None:
    if not tmp:
        return
    try:
        os.unlink(tmp)
    except FileNotFoundError:
        pass
    except OSError as exc:
        ev("output.tmp_cleanup_error", {"tmp": tmp, "err": str(exc)}, "warn")


def _fetch_view(u, subfolder: str, filename: str, tmp_dir: str):
    """流式下载到 outputs 之外的临时文件 → (status, tmp, bytes, sha256)。

    只有完整收到非空 200 响应才返回 tmp；非 200、空响应或中途断连都不留下半成品。
    """
    query = "/view?type=output&filename=" + urllib.parse.quote(filename)
    if subfolder:
        query += "&subfolder=" + urllib.parse.quote(subfolder)
    conn = http.client.HTTPConnection(u[0], u[1], timeout=300)
    tmp = None
    try:
        conn.request("GET", query)
        resp = conn.getresponse()
        if resp.status != 200:
            return resp.status, None, 0, None
        expected = resp.getheader("Content-Length")
        expected = int(expected) if expected is not None else None
        fd, tmp = tempfile.mkstemp(prefix=".h3-artifact-", dir=tmp_dir)
        digest = hashlib.sha256()
        size = 0
        with os.fdopen(fd, "wb") as fh:
            while True:
                chunk = resp.read(VIEW_CHUNK)
                if not chunk:
                    break
                fh.write(chunk)
                digest.update(chunk)
                size += len(chunk)
            fh.flush()
            os.fsync(fh.fileno())
        if expected is not None and expected != size:
            raise OSError(f"incomplete /view response: got {size} of {expected} bytes")
        if size == 0:
            _cleanup_tmp(tmp)
            tmp = None
            return resp.status, None, 0, None
        os.chmod(tmp, 0o600)
        return resp.status, tmp, size, digest.hexdigest()
    except BaseException:
        _cleanup_tmp(tmp)
        raise
    finally:
        conn.close()


def _backfill_outputs(data: bytes, u=None):
    """把远端产物落到受管 outputs 目录，主进程只认本地普通文件（nlink==1）。
    产物只存在于跑出它的那个实例 → 按亲和表取，取不到再轮询其余实例（§11.1）。"""
    if not OUTPUTS_DIR:
        return
    try:
        hist = json.loads(data.decode("utf-8"))
    except Exception:
        return
    if not isinstance(hist, dict):
        return
    for subfolder, filename in _output_items(hist):
        key = (subfolder, filename)
        if key in BACKFILLED:
            continue
        bound = find_artifact(subfolder, filename) or u
        order, seen = [], set()
        for cand in ([bound] if bound else []) + cluster():
            if cand is not None and _key(cand) not in seen:
                seen.add(_key(cand))
                order.append(cand)
        target_dir = os.path.join(OUTPUTS_DIR, subfolder) if subfolder else OUTPUTS_DIR
        target = os.path.join(target_dir, filename)
        with _guard(target_dir):
            if os.path.isfile(target):
                with _state_lock:
                    BACKFILLED.add(key)
                _save_state()
                continue
            tmp, src, size, sha256 = None, None, 0, None
            # 临时文件放在 outputs 之外，避免破坏「命名空间内唯一文件」校验
            tmp_dir = os.path.dirname(os.path.abspath(OUTPUTS_DIR))
            for cand in order:
                try:
                    status, got_tmp, got_size, got_sha = _fetch_view(
                        cand, subfolder, filename, tmp_dir)
                except Exception as e:
                    ev("output.backfill_error", {"filename": filename, "upstream": _key(cand),
                                                 "err": str(e)}, "warn")
                    continue
                if status == 200 and got_tmp:
                    tmp, src, size, sha256 = got_tmp, cand, got_size, got_sha
                    break
                ev("output.fetch_failed", {"filename": filename, "status": status,
                                           "upstream": _key(cand)}, "warn")
            if tmp is None:
                continue
            try:
                os.makedirs(target_dir, mode=0o700, exist_ok=True)
                os.replace(tmp, target)
                tmp = None
            finally:
                _cleanup_tmp(tmp)
            with _state_lock:
                BACKFILLED.add(key)
            bind_artifact(subfolder, filename, src)
            STATS["backfilled"] += 1
            ev("output.backfilled", {"target": target, "bytes": size, "upstream": _key(src),
                                     "sha8": sha256[:8]})



# ---- /ws 只读旁路：把远端推进度变成事件 ---------------------------------------
# 一次 H3 生成 95% 的时间落在「prompt.submitted → history.normalized」之间，而那段里原本
# 只有每 ~2 s 一次的 /history 轮询 —— 人在 TUI 上分不清是远端在跑、在排队，还是我方链路断了。
# ComfyUI 每个采样步都往 /ws 推 progress / executing / status 帧，而这条隧道本来就在 shim 手里
# （up→client 方向已经在 recv→sendall），所以这里只加「每帧一次 bytes.find」，命中才解码：
# 不新增任何上游请求（对比 /queue —— 那响应带整张 prompt 图，MiB 级）。
# 刻意不实现 WS 分帧：recv(65536) 的切块可能把一帧劈开 —— 劈开就少一条事件，
# 但转发的字节必须一个不改（旁路只读，不碰 graph、不碰产物、不碰转发）。
# 实测 ComfyUI 用 json.dumps 默认分隔符：{"type": "progress", ...} 冒号后带空格，
# 匹配必须容忍空白，写死 "type":"progress" 会永远不命中。
_JSON = json.JSONDecoder()
_WS_MARKS = (("progress", b'"type": "progress"'), ("executing", b'"type": "executing"'),
             ("status", b'"type": "status"'),
             ("execution_error", b'"type": "execution_error"'))
REMOTE_PROGRESS_EVERY = 2.0   # 20 步的生成不该变成 20 行日志
REMOTE_EV_MAX = 120           # 单次 WS 会话的事件上限：观测不能把日志写爆


_WS_STATS_DEFAULT = object()    # 区分「没传」与「故意不写 STATS」：Design 传 None，就是要不写


def _ws_note(chunk: bytes, st: dict, emit=None, stats=_WS_STATS_DEFAULT) -> None:
    """解码远端推的进度帧 → 事件 + STATS。

    计数写进 STATS 后由 30 s 心跳顺带带出去，所以即便事件被节流、日志被截断，
    TUI 也总能拿到「最后一次已知进度」；反过来，事件按节流发是为了 ③ 段的
    时间线不被采样步淹没。一个块里可能连了好几帧 → 取**最后**一帧更新计数，
    否则心跳会报出陈旧步数。解析失败一律静默 —— 这一帧丢掉，转发不受影响。

    扫描器只有一份：Design 反代也用它（`emit` 指它自己的日志、`stats=None` 不写
    这里的 STATS、`mine` 是在飞的 prompt 表）。`st["mine"]` 不是 None 时，prompt_id
    不在表里的帧直接丢 —— 三张 4090 是共用的，别人 job 也往同一条流上推帧；
    而且**选帧阶段**就丢，否则别人那帧排在后面会把我们这一帧整个顶掉。
    `st["on_frame"](pid, name, data)` 对每一帧归我们的都回调（在节流与去重之前），
    旁路读者（Design 的台账）才不会因为节流丢掉收线信号。
    """
    emit = emit or ev
    if stats is _WS_STATS_DEFAULT:
        stats = STATS                         # 调用时再取：测试会换掉整个 STATS 字典
    if st["n"] >= REMOTE_EV_MAX:
        return
    for name, mark in _WS_MARKS:
        pos, obj, tries = 0, None, 0
        while tries < 16:                       # 每帧一次 find；上限只是给畸形流量兜底
            j = chunk.find(mark, pos)
            if j < 0:
                break
            pos, tries = j + len(mark), tries + 1
            k = chunk.rfind(b"{", 0, j)         # 含这个 "type" 的那个对象的外层 '{'
            if k < 0:
                continue
            try:
                got = _JSON.raw_decode(chunk[k:k + 2048].decode("utf-8", "ignore"))[0]
            except ValueError:                  # 被切块劈开 / 不是合法 JSON：这一帧丢掉
                continue
            if isinstance(got, dict) and got.get("type") == name:
                bd = got.get("data") or {}
                bp = bd.get("prompt_id") or ""
                # 归属必须在**选帧**时就判掉：一个块里连了好几帧时只留最后一帧，
                # 别人 job 的帧若排在后面，会把我们这一帧整个顶掉（进度与收线信号一起丢）
                if st.get("mine") is not None and bp and bp not in st["mine"]:
                    continue
                hook = st.get("on_frame")
                if hook is not None:
                    try:
                        hook(bp, name, bd)        # 旁路读者：每帧都通知，不受节流与去重影响
                    except Exception:            # 它自己怎么都行，别冒进转发路径
                        pass
                if name == "executing" and bd.get("node") is not None:
                    # 同一个块里「带节点」和「node:null 收线」连着来时只留后者；
                    # 不把节点记下来，收线那条会被当成「没头没尾」而整个丢掉
                    st["shadow_node"] = bd["node"]
                    if stats is not None:
                        stats["remote_node"] = bd["node"]
                obj = got                       # 事件/计数只取最后一帧（同一 chunk 内）
        if obj is None:
            continue
        data = obj.get("data") or {}
        pid = data.get("prompt_id") or ""
        now = time.time()
        if name == "progress":
            val, mx = data.get("value"), data.get("max")
            if stats is not None:
                stats["remote_value"], stats["remote_max"] = val, mx
                stats["remote_at"] = int(now * 1000)
            if now - st["prog_at"] < REMOTE_PROGRESS_EVERY:
                continue                        # 计数照更新，事件按节流发
            st["prog_at"] = now
            out = {"value": val, "max": mx, "prompt_id": pid, "via": st.get("via", "tunnel")}
        elif name == "executing":
            node = data.get("node")
            if node is None:
                # 收尾帧：先认归属，再谈去重 —— 集群上别人的 job 也会推 node:null，
                # 若先按 node 去重，它那一条会把我们这条吃掉，探针就只能等 idle 上限收线
                if st.get("watch") == pid:
                    st["done"] = True
                if st["node"] is None and st.get("shadow_node") is None:
                    continue
            elif node == st["node"]:
                continue
            st["node"] = node
            if stats is not None:
                stats["remote_node"] = node
            out = {"node": node, "prompt_id": pid, "via": st.get("via", "tunnel")}
        elif name == "status":
            qr = ((data.get("status") or {}).get("exec_info") or {}).get("queue_remaining")
            if qr == st["qr"]:
                continue
            st["qr"] = qr
            if stats is not None:
                stats["queue_remaining"] = qr
            out = {"queue_remaining": qr, "prompt_id": pid, "via": st.get("via", "tunnel")}
            # queue_remaining > 0 = 远端在排队，不是这张卡在跑我们的图；
            # 真 ComfyUI 的 status 帧不带 prompt_id（pid 会是空串）→ 它是队列状态，不是某张图的进度
        else:                                   # execution_error：远端侧的失败原因，只发一次
            if st["err"]:
                continue
            st["err"] = True
            st["n"] += 1
            emit("remote.error", {"node_id": data.get("node_id"), "node_type": data.get("node_type"),
                                  "exception_type": data.get("exception_type"), "prompt_id": pid,
                                  "via": st.get("via", "tunnel")}, "warn")
            continue
        st["n"] += 1
        emit("remote." + name, out)


# ---- 在飞 prompt 的只读 /ws 探针 ----------------------------------------------
# 光靠隧道旁路不够：实测 LibTV 自己在提交后 ~16 s 就把 /ws 关了
# （attempt #33：prompt.submitted 在 t+4.3 s、ws.closed 在 t+20.7 s，而 job 跑到 t+196.9 s），
# 所以 ③ 段那三分钟我方一帧进度都收不到，台账 lastProgressPercent 也停在 6%。
# 于是 shim 自己接一条 /ws：握手之后一个字节都不发（只读）、不进亲和表（clientId 用
# h3-probe 前缀，永不 bind_client）、不重连、每个 prompt 至多一条、寿命与空闲都有硬上限。
# 一条探针 = 一次握手 + 几十个百字节帧；比为了看进度去轮 /queue（响应带整张 prompt 图）便宜得多。
PROBE_PREFIX = "h3-probe"
PROBE_MAX_LIFE = 900.0     # 一次 H3 生成 p99 也就 6 分钟；超过就是探针自己漏了
PROBE_IDLE = 300.0         # 连续 5 min 没帧 = 远端不会再往这条流推东西
PROBE_MAX = 4              # 并发上限：LibTV 没有并发入口，这里只是防泄漏兜底
_probes: dict = {}
_probes_lock = threading.Lock()


def _progress_probe(u, prompt_id: str, emit=None, stats=_WS_STATS_DEFAULT,
                    prefix: str = PROBE_PREFIX, via: str = "probe",
                    on_frame=None, mine=None) -> None:
    """盯住一个 prompt 在远端的进度；只读，任何失败都不影响转发路径。

    扫描器与上限只有一份：Design 反代也挂同一条探针（`emit` 指它自己的日志、
    `stats=None` 不写这里的 STATS、`prefix` 换口、`mine` 只认我们这个 prompt_id、
    `on_frame` 让它的台账不漏收线帧）。默认参数 = 通路 1 原有行为。
    """
    pid = str(prompt_id)
    emit = emit or ev
    with _probes_lock:
        if pid in _probes:
            return
        if len(_probes) >= PROBE_MAX:
            emit("ws.probe_skipped", {"reason": "max_probes", "prompt_id": pid,
                                      "live": len(_probes)}, "warn")
            return
        _probes[pid] = True
    st = {"prog_at": 0.0, "node": "", "qr": None, "err": False, "n": 0,
          "watch": pid, "done": False, "via": via, "seen": time.time()}
    if on_frame is not None:
        st["on_frame"] = on_frame
    if mine is not None:
        st["mine"] = mine
    sock, why, t0, nbytes, frames = None, "unknown", time.time(), 0, 0
    try:
        sock = socket.create_connection((u[0], u[1]), timeout=15)
        handshake = (f"GET /ws?clientId={prefix}-{pid[:8]} HTTP/1.1\r\n"
                     f"Host: {_key(u)}\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                     f"Sec-WebSocket-Key: {base64.b64encode(os.urandom(16)).decode()}\r\n"
                     "Sec-WebSocket-Version: 13\r\n\r\n").encode()
        sock.sendall(handshake)
        head = b""
        while b"\r\n\r\n" not in head and len(head) < 65536:
            piece = sock.recv(4096)
            if not piece:
                break
            head += piece
        if not head.startswith(b"HTTP/1.1 101"):
            why = "no_101 " + head[:32].decode("utf-8", "replace").strip()
        else:
            emit("ws.probe_open", {"prompt_id": pid, "upstream": _key(u), "via": via})
            rest = head.split(b"\r\n\r\n", 1)[1]      # 101 之后可能已经跟着帧
            if rest:
                _ws_note(rest, st, emit=emit, stats=stats)
            sock.settimeout(5.0)                      # 每 5 s 醒一次，检查 done / 上限
            while True:
                if st["done"]:
                    why = "prompt_done"
                    break
                now = time.time()
                if now - t0 > PROBE_MAX_LIFE:
                    why = "max_life"
                    break
                if now - st["seen"] > PROBE_IDLE:
                    why = "idle"
                    break
                try:
                    data = sock.recv(65536)
                except socket.timeout:
                    continue
                except OSError as exc:
                    why = f"recv_error {type(exc).__name__}"
                    break
                if not data:
                    why = "closed_by_remote"
                    break
                nbytes += len(data)
                frames += 1
                st["seen"] = time.time()
                _ws_note(data, st, emit=emit, stats=stats)
    except Exception as exc:                          # 探针是旁路：它自己怎么都行，别冒出去
        why = f"probe_error {type(exc).__name__}"
    finally:
        with _probes_lock:
            _probes.pop(pid, None)
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass
        quiet = ("prompt_done", "closed_by_remote", "idle", "max_life")
        emit("ws.probe_closed", {"prompt_id": pid, "upstream": _key(u), "why": why,
                                 "bytes": nbytes, "frames": frames,
                                 "secs": round(time.time() - t0, 1), "via": via},
             "info" if why in quiet else "warn")


class Handler(BaseHTTPRequestHandler):

    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        pass   # 访问日志由 http.request 事件取代（原始 access log 不可解析，还会灌满文件）

    # ---- helpers -------------------------------------------------------
    def _read_body(self) -> bytes:
        n = int(self.headers.get("Content-Length") or 0)
        return self.rfile.read(n) if n else b""

    def _reply(self, status: int, reason, hdrs, data: bytes):
        # Content-Length 必须自己算：keep-alive 语义是 §3.3 绑定连接的前提
        self.send_response(status, reason)
        for k, v in hdrs:
            if k.lower() in ("transfer-encoding", "connection", "content-length"):
                continue
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _roundtrip(self, u, body: bytes):
        """一次上游往返（转发前剥掉 6 个签名头）→ (status, reason, headers, data)。"""
        conn = http.client.HTTPConnection(u[0], u[1], timeout=300)
        try:
            headers = {k: v for k, v in self.headers.items()
                       if k.lower() not in SIGNED_HEADERS
                       and k.lower() not in ("host", "connection", "upgrade")}
            conn.request(self.command, self.path, body=body or None, headers=headers)
            resp = conn.getresponse()
            return resp.status, resp.reason, resp.getheaders(), resp.read()
        finally:
            conn.close()

    def _probe_history(self, pid: str):
        """亲和表未命中（shim 重启过）：并发问每个实例「这个 prompt 在你那儿吗」，
        取首个含该 key 者 —— history 是实例本地的，猜错就是永远 pending。"""
        def one(u):
            d = _get_json(u, "/history/" + urllib.parse.quote(pid), timeout=10)
            return u if isinstance(d, dict) and d.get(pid) else None
        with ThreadPoolExecutor(max_workers=max(1, len(cluster()))) as pool:
            for hit in pool.map(one, cluster()):
                if hit is not None:
                    return hit
        return None

    def _route(self, path: str, body: bytes) -> tuple:
        """这次请求该发给哪个实例；顺带把 client_id 记进 self._cid 供提交后绑定。"""
        qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
        self._cid = (qs.get("clientId") or qs.get("client_id") or [""])[0]
        if self.command == "POST" and path == "/prompt":
            try:
                obj = json.loads(body.decode("utf-8")) if body else {}
            except Exception:
                obj = {}
            self._cid = str(obj.get("client_id") or self._cid)
            self._fp = workflow_signature(obj)
            return _pick(assets=_graph_assets(obj), sticky=find_client(self._cid),
                         soft=find_graph(self._fp), fp=self._fp, reason="prompt")
        if self.command == "GET" and path.startswith("/history/"):
            pid = path[len("/history"):].strip("/")
            u = find_prompt(pid)
            if u is None:
                u = self._probe_history(pid)
                if u is not None:
                    bind_prompt(pid, u)
                    ev("history.route_recovered", {"prompt_id": pid, "upstream": _key(u)})
            return u or _pick(reason="history-miss")
        if path == "/view":
            sub = (qs.get("subfolder") or [""])[0]
            fn = (qs.get("filename") or [""])[0]
            self._artifact = (sub, fn)
            return find_artifact(sub, fn) or _pick(reason="view")
        # 其余（/object_info、/extensions、裸 /history…）跟着当前会话走，保证同一实例视角
        return find_client(self._cid) or _pick()

    def _fanout_upload(self, body: bytes):
        """上传时还不知道后面会选哪个实例，而输入素材必须存在于真正跑图的那个
        → 每个实例都存一份，并把「哪个实例确实持有这个文件名」记进亲和表。
        ComfyUI 撞名会静默改名（name_0001.png），三实例各存各的 → 只认名字对得上的。"""
        def one(u):
            try:
                return (u,) + self._roundtrip(u, body)
            except OSError as exc:
                return (u, 502, "Bad Gateway", [], str(exc).encode())
        with ThreadPoolExecutor(max_workers=max(1, len(cluster()))) as pool:
            outs = {_key(r[0]): r for r in pool.map(one, cluster())}
        ok = [v for v in outs.values() if v[1] == 200]
        if not ok:
            STATS["upstream_errors"] += 1
            ev("upstream.error", {"method": "POST", "path": "/upload", "err": "所有实例都失败",
                                  "cluster": [_key(u) for u in cluster()]}, "error")
        names = {}
        for u, st, _reason, _hdrs, data in outs.values():
            if st != 200:
                continue
            try:
                nm = json.loads(data.decode("utf-8")).get("name")
            except Exception:
                nm = None
            if nm:
                note_asset(str(nm), u)
                names.setdefault(str(nm), []).append(_key(u))
        if len(names) > 1:
            ev("upload.name_divergence", {"names": names}, "warn")
        u, status, reason, hdrs, data = (ok or list(outs.values()))[0]
        raw = data
        data = _normalize_upload(data)
        STATS["requests"] += 1
        STATS["uploads"] += 1
        STATS["last_path"], STATS["last_status"] = "upload", status
        if H3_DEBUG_DIR:
            _dump(os.path.join(H3_DEBUG_DIR, "upload_raw.json"), raw)
            _dump(os.path.join(H3_DEBUG_DIR, "upload.json"), data)
        if raw != data:
            ev("upload.normalized", {"status": status,
                                     "dropped_keys": NORM.get("upload_dropped_keys"),
                                     "asset_dropped": NORM.get("upload_asset_dropped")})
        ev("http.request", {"method": "POST", "path": "upload", "status": status,
                            "upstream": _key(u), "fanout": sorted(outs)})
        self._reply(status, reason, hdrs, data)

    def _history_all(self):
        """裸 /history 在多实例下必须聚合，否则 LibTV 只看得到一张卡的历史。"""
        merged = {}
        for u in cluster():
            d = _get_json(u, self.path, timeout=30)
            if isinstance(d, dict):
                for pid in d:
                    bind_prompt(pid, u)
                merged.update(d)
        data = _normalize_history(json.dumps(merged).encode("utf-8"))
        STATS["requests"] += 1
        STATS["history_polls"] += 1
        STATS["last_path"], STATS["last_status"] = "history", 200
        _backfill_outputs(data)
        ev("http.request", {"method": "GET", "path": "history", "status": 200,
                            "entries": len(merged), "cluster": [_key(u) for u in cluster()]})
        self._reply(200, "OK", [("Content-Type", "application/json")], data)

    def _prompt_roundtrip(self, body: bytes, u: tuple):
        """POST /prompt 的转发；返回 (status, reason, hdrs, data, u)。

        只有**连接级失败**（OSError：拒绝、重置、超时）才换其余实例重试 —— 那边根本没建成作业，
        重投不会重复出片。远端一旦回过响应就绝不改道：哪怕是非 200，也可能是「已入队但校验失败」，
        重投 = 同一张图跑两遍；400 这类业务拒绝同样原样回给主进程。"""
        first_err = None
        for idx, target in enumerate((u,) + tuple(x for x in cluster() if _key(x) != _key(u))):
            try:
                status, reason, hdrs, data = self._roundtrip(target, body)
            except http.client.HTTPException as exc:
                # 连接活着但响应不可解析（对端没应答就断）同样算「未被接受」，可以改道；
                # 它不是 OSError 子类，漏接会让整条连接 502 给主进程。
                STATS["upstream_errors"] += 1
                ev("upstream.error", {"method": "POST", "path": "/prompt", "err": repr(exc),
                                      "upstream": _key(target)}, "error")
                first_err = OSError(repr(exc))
                continue
            except OSError as exc:
                STATS["upstream_errors"] += 1
                ev("upstream.error", {"method": "POST", "path": "/prompt", "err": str(exc),
                                      "upstream": _key(target)}, "error")
                first_err = exc
                continue
            if idx:
                ev("prompt.rerouted", {"attempt": idx, "upstream": _key(target), "status": status},
                   "warn")
            return status, reason, hdrs, data, target
        raise first_err

    def _proxy(self, body: bytes, u: tuple):
        path = self.path.split("?")[0]
        try:
            if self.command == "POST" and path == "/prompt":
                status, reason, hdrs, data, u = self._prompt_roundtrip(body, u)
            else:
                status, reason, hdrs, data = self._roundtrip(u, body)
        except (OSError, http.client.HTTPException) as exc:
            # HTTPException（如 RemoteDisconnected）同样算「上游没应答」，必须收敛成 502；
            # 漏接会让异常冒到 handle_one_request，连接无响应直接断给主进程。
            if path != "/prompt":   # /prompt 的逐实例 upstream.error 已在 _prompt_roundtrip 里记过，别重复计
                STATS["upstream_errors"] += 1
                ev("upstream.error", {"method": self.command, "path": path, "err": str(exc),
                                      "upstream": _key(u)}, "error")
            self.send_error(502, "Bad Gateway")
            return
        cls = _path_class(path)
        STATS["requests"] += 1
        STATS["last_path"], STATS["last_status"] = cls, status
        if H3_DEBUG_DIR and self.command == "POST" and path == "/prompt":
            _dump(os.path.join(H3_DEBUG_DIR, "prompt.json"), body)
        if H3_DEBUG_DIR and self.command == "GET" and path.startswith("/history/"):
            pid = path[len("/history/"):].strip("/") or "unknown"
            safe_pid = urllib.parse.quote(pid, safe="")
            if len(safe_pid) > 120:
                safe_pid = hashlib.sha256(pid.encode("utf-8")).hexdigest()
            _dump(os.path.join(H3_DEBUG_DIR, f"history-{safe_pid}.json"), data)
        # /view：产物坐标的亲和丢了（重启过 / 表被剪）就按其余实例轮询补一次；
        # 取到了就把坐标绑到真正持有它的实例，后续预览不再重复探测
        if cls == "view":
            sub, fn = getattr(self, "_artifact", ("", ""))
            if status != 200:
                for other in cluster():
                    if _key(other) == _key(u):
                        continue
                    try:
                        st2, r2, h2, d2 = self._roundtrip(other, body)
                    except OSError:
                        continue
                    if st2 == 200 and d2:
                        status, reason, hdrs, data, u = st2, r2, h2, d2, other
                        ev("view.route_recovered", {"filename": fn, "upstream": _key(other)})
                        break
            if fn and status == 200:
                bind_artifact(sub, fn, u)
        # 归一化必须与调试落盘解耦：关掉取证时契约照样要守
        if self.command == "GET" and path.startswith("/history"):
            STATS["history_polls"] += 1
            raw = data
            data = _normalize_history(data)
            if raw != data:
                ev("history.normalized", {"dropped_keys": NORM.get("history_dropped_keys"),
                                          "bytes": len(raw) - len(data)})
        # 产物必须在主进程读到 completed 历史之前落到本地磁盘
        if self.command == "GET" and status == 200 and path.startswith("/history"):
            _backfill_outputs(data, u)
        if cls == "prompt":
            pid = None
            try:
                pid = json.loads(data).get("prompt_id")
            except Exception:
                pass
            STATS["prompts"] += 1
            STATS["last_prompt_id"] = pid
            # 陈旧进度不能留给下一次：TUI 会把上一次采样步数当成新 attempt 的
            for _k in ("remote_value", "remote_max", "remote_at", "remote_node"):
                STATS.pop(_k, None)
            if status == 200 and pid:
                bind_prompt(str(pid), u)
                bind_client(self._cid, u)     # 之后 /ws、/history、/view 都回到这个实例
                if getattr(self, "_fp", ""):
                    with _state_lock:
                        STATE["last_sig"] = self._fp   # 下次 /ws 先当它是同一个工作流
                    bind_graph(self._fp, u)            # 同流同卡：权重是热的
                # ③ 段没有别的进度源（LibTV 的 /ws 十几秒就关），只读探针挂在这条 job 上
                threading.Thread(target=_progress_probe, args=(u, str(pid)), daemon=True).start()
            ev("prompt.submitted" if status == 200 else "prompt.rejected",
               {"prompt_id": pid, "status": status, "upstream": _key(u)},
               "info" if status == 200 else "error")
        ev("http.request", {"method": self.command, "path": cls, "status": status,
                            "upstream": _key(u)})
        self._reply(status, reason, hdrs, data)

    # ---- routes --------------------------------------------------------
    def _handle(self):
        path = self.path.split("?")[0]
        body = self._read_body()
        self._cid = ""

        if path == "/.libtv/h3/challenge":
            STATS["challenges"] += 1
            nonce_hex = self.headers.get("X-LibTV-H3-Challenge-Nonce", "")
            nonce = bytes.fromhex(nonce_hex)
            s = SESSION
            proof = hmac_hex(s["secret"], [WU, u32be(s["generation"]), s["instance"], nonce])
            # nf(): 响应 body 必须为空，凭证放在响应头（It() 读 rawHeaders）
            self.send_response(200)
            self.send_header("X-LibTV-H3-Version", "1")
            self.send_header("X-LibTV-H3-Generation", str(s["generation"]))
            self.send_header("X-LibTV-H3-Instance", s["instance"].hex())
            self.send_header("X-LibTV-H3-Proof", proof)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return

        if path == "/system_stats":
            # qu() 只看 devices[0]/os/python 这几项；取哪个实例都行，但要取「当前最优」那个，
            # 并且保留它的真实显存数字便于观察。改写只碰 §3.5 那 4 个字段。
            STATS["system_stats"] += 1
            chosen = _pick()
            order = [chosen] + [x for x in cluster() if _key(x) != _key(chosen)]
            data = None
            for u in order:
                try:
                    conn = http.client.HTTPConnection(u[0], u[1], timeout=15)
                    conn.request("GET", self.path)
                    resp = conn.getresponse()
                    raw = resp.read()
                    conn.close()
                    if resp.status == 200:
                        data = rewrite_system_stats(raw)
                        STATS["last_path"], STATS["last_status"] = "system_stats", 200
                        ev("http.request", {"method": "GET", "path": "system_stats", "status": 200,
                                            "upstream": _key(u)})
                        break
                except OSError as exc:
                    STATS["upstream_errors"] += 1
                    ev("upstream.error", {"method": "GET", "path": "system_stats", "err": str(exc),
                                          "upstream": _key(u)}, "error")
            if data is None:
                STATS["last_path"], STATS["last_status"] = "system_stats", 502
                self.send_error(502)
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return

        if path.startswith("/upload"):
            self._fanout_upload(body)
            return

        if self.command == "GET" and path == "/history" and len(cluster()) > 1:
            self._history_all()
            return

        self._proxy(body, self._route(path, body))

    do_GET = do_POST = do_PUT = do_DELETE = do_PATCH = _handle

    # ---- WebSocket 隧道 -------------------------------------------------
    def do_UPGRADE(self):  # pragma: no cover - dispatched manually
        pass

    def handle_one_request(self):
        # 拦截 Upgrade 请求，做 TCP 隧道
        try:
            self.raw_requestline = self.rfile.readline(65537)
            if not self.raw_requestline:
                self.close_connection = True
                return
            if not self.parse_request():
                return
            if (self.headers.get("Upgrade") or "").lower() == "websocket":
                self._ws_tunnel()
                self.close_connection = True
                return
            mname = "do_" + self.command
            method = getattr(self, mname, None)
            if method is None:
                self.send_error(501)
            else:
                method()
            self.wfile.flush()
        except TimeoutError:
            self.close_connection = True

    def _ws_tunnel(self):
        # WS 升级时拿不到 prompt_id，只能靠 clientId 认会话 → 这里就是亲和绑定的起点
        qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
        cid = (qs.get("clientId") or qs.get("client_id") or [""])[0]
        # /ws 在 /prompt 之前到达，且这个 client 会被硬绑到选中的实例 → 同流同卡的偏好必须在这里生效
        sig = _last_sig()
        u = find_client(cid) or _pick(soft=find_graph(sig), fp=sig, reason="ws")
        bind_client(cid, u)
        ev("ws.routed", {"client": cid[:8], "upstream": _key(u)})
        # 转发 upgrade 请求（剥离签名头）
        try:
            upstream = socket.create_connection((u[0], u[1]), timeout=15)
        except OSError as exc:
            # handle_one_request 只捕 TimeoutError；不在这里收掉就会把 traceback 打进 stderr
            # （主进程白名单外日志），客户端也拿不到 502。事件走 JSONL，别写 stderr。
            ev("ws.connect_failed", {"upstream": _key(u), "err": type(exc).__name__}, "warn")
            self.send_error(502)
            return
        lines = [f"{self.command} {self.path} HTTP/1.1"]
        for k, v in self.headers.items():
            if k.lower() in SIGNED_HEADERS or k.lower() in ("host",):
                continue
            if k.lower() == "connection":
                v = "Upgrade"
            lines.append(f"{k}: {v}")
        lines.insert(1, f"Host: {_key(u)}")   # 上面剥了 Host，这里补上游地址
        upstream.sendall(("\r\n".join(lines) + "\r\n\r\n").encode())

        # 读上游 101 响应头
        buf = b""
        while b"\r\n\r\n" not in buf:
            chunk = upstream.recv(4096)
            if not chunk:
                self.send_error(502)
                return
            buf += chunk
        head, rest = buf.split(b"\r\n\r\n", 1)
        self.wfile.write(head + b"\r\n\r\n")
        self.wfile.flush()
        if rest:
            # 这几字节是上游在 101 响应里顺带推来的首批 WS 帧，必须转给客户端；
            # 之前误用 upstream.sendall(rest) 回灌上游，既丢帧又污染上游流。
            self.wfile.write(rest)
            self.wfile.flush()

        def pump(src, dst, label):
            total = 0
            seen = {"prog_at": 0.0, "node": "", "qr": None, "err": False, "n": 0}
            try:
                while True:
                    data = src.recv(65536)
                    if not data:
                        break
                    dst.sendall(data)
                    if label == "up->client":
                        _ws_note(data, seen, stats=STATS)   # 只读旁路；内部吞掉一切解析异常
                    total += len(data)
                    if total >= 512:
                        ev("ws.forwarded", {"label": label, "bytes": total})
                        total = 0
            except OSError:
                pass
            finally:
                ev("ws.closed", {"label": label})
                try:
                    dst.shutdown(socket.SHUT_WR)
                except OSError:
                    pass

        client = self.connection
        t1 = threading.Thread(target=pump, args=(client, upstream, "client->up"))
        t2 = threading.Thread(target=pump, args=(upstream, client, "up->client"))
        t1.start(); t2.start(); t1.join(); t2.join()


def main():
    global SESSION, OUTPUTS_DIR, H3_DEBUG_DIR
    argv = sys.argv[1:]
    for i, a in enumerate(argv):
        if a == "--output-directory" and i + 1 < len(argv):
            OUTPUTS_DIR = argv[i + 1]
    _apply_upstream_config()
    cluster_note = [_key(u) for u in cluster()]
    if H3_DEBUG_DIR:
        try:
            os.makedirs(H3_DEBUG_DIR, exist_ok=True)
        except OSError:
            H3_DEBUG_DIR = None
    try:
        os.makedirs(LOG_DIR, exist_ok=True)
        sys.stderr = open(ERR_PATH, "a", buffering=1)   # traceback 兜底；事件流另走 h3-shim.log
    except OSError:
        pass
    _load_state()   # 亲和表 + 已回写集合跨进程活着：重启后仍能取到产物、不重复下载
    ev("start", {"pid": os.getpid(), "upstream": f"{UPSTREAM_HOST}:{UPSTREAM_PORT}",
                 "cluster": cluster_note, "policy": UPSTREAM_POLICY,
                 "profile": UPSTREAM_PROFILE, "routes": ROUTE_FILE,
                 "outputs": OUTPUTS_DIR, "debug_dir": H3_DEBUG_DIR,
                 # 主进程 spawn 时一定给 --output-directory；没有它就是我方手工/测试起的。
                 # ctl explain 靠这个标记把非生产事件从证据里剔除（手工 shim 会与受管实例抢同一个 local-h3）
                 "host_spawned": bool(OUTPUTS_DIR)})
    SESSION = read_bootstrap()
    ev("bootstrap", {"generation": SESSION["generation"], "instance": SESSION["instance"].hex()[:16]})
    nodes = fetch_nodes()
    ev("nodes.fetched", {"count": len(nodes), "source": NODES_SOURCE})

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]

    att = build_attestation(port, nodes, "0" * 64)
    ev("attestation.built", {"port": port, "bytes": len(att), "nodes": len(nodes)})
    # 父进程从 stdio[3]（fd 3）读取报告，EOF 时调用 finishReport()；stdout 仅是日志流
    try:
        os.write(3, att)
        os.close(3)
        ev("attestation.sent", {"via": "fd3"})
    except OSError as exc:
        ev("attestation.fd3_failed", {"via": "stdout", "err": str(exc)}, "warn")
        sys.stdout.buffer.write(att)
        sys.stdout.buffer.flush()
        sys.stdout.buffer.close()

    # 保持 stdin 打开（父进程 liveness 语义），服务直到被杀
    def drain_stdin():
        try:
            while True:
                if not sys.stdin.buffer.read(4096):
                    break
        except Exception:
            pass
        os._exit(0)

    threading.Thread(target=drain_stdin, daemon=True).start()
    threading.Thread(target=heartbeat, daemon=True).start()
    server.serve_forever()


if __name__ == "__main__":
    main()
