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

上游端口不能靠环境变量指定（主进程 spawn 时会清洗环境），改读 local-h3/shim-upstream.json。

协议细节全部来自 app.asar 逆向（见 RESEARCH.md §4.6）。
"""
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
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

UPSTREAM_HOST = os.environ.get("H3_SHIM_UPSTREAM", "10.203.3.52")
UPSTREAM_PORT = int(os.environ.get("H3_SHIM_UPSTREAM_PORT", "8000"))
# 主进程 spawn 时会清洗环境变量，指定实例改用 sidecar：local-h3/shim-upstream.json
UPSTREAM_CONFIG = os.path.expanduser("~/Library/Application Support/LibTV/local-h3/shim-upstream.json")

OUTPUTS_DIR = None          # 来自 --output-directory
H3_DEBUG_DIR = "/tmp/h3_probe"   # 置空即关闭取证落盘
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
        ev("heartbeat", dict(STATS, norm=NORM or None))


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


def fetch_nodes() -> list:
    try:
        conn = http.client.HTTPConnection(UPSTREAM_HOST, UPSTREAM_PORT, timeout=15)
        conn.request("GET", "/object_info")
        resp = conn.getresponse()
        body = resp.read()
        conn.close()
        return list(json.loads(body).keys())
    except Exception as e:
        ev("object_info.failed", {"err": str(e)}, "warn")
        # 兜底：报告 catalog requiredNodes（升序）
        return sorted([
            "BasicGuider", "BasicScheduler", "CLIPLoader", "ComfyMathExpression",
            "ComfySwitchNode", "CreateVideo", "GetImageSize", "GetVideoComponents",
            "ImageScaleToTotalPixels", "KSamplerSelect", "LoadAudio", "LoadImage",
            "LoadVideo", "LoraLoaderModelOnly", "MiniMaxH3ImageToVideo",
            "MiniMaxH3ReferenceToVideo", "PrimitiveBoolean", "PrimitiveFloat",
            "PrimitiveInt", "PrimitiveStringMultiline", "RandomNoise",
            "ResolutionSelector", "SamplerCustomAdvanced", "SaveVideo", "UNETLoader",
            "VAEDecode", "VAEDecodeAudio", "VAELoader",
        ])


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


def _apply_upstream_config():
    """sidecar 优先于环境变量，用于指定跑在哪台 4090 上。"""
    global UPSTREAM_HOST, UPSTREAM_PORT
    try:
        with open(UPSTREAM_CONFIG, "r", encoding="utf-8") as fh:
            cfg = json.load(fh)
    except FileNotFoundError:
        return
    except Exception as e:
        ev("upstream_config.error", {"path": UPSTREAM_CONFIG, "err": str(e)}, "warn")
        return
    UPSTREAM_HOST = str(cfg.get("host") or UPSTREAM_HOST)
    UPSTREAM_PORT = int(cfg.get("port") or UPSTREAM_PORT)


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


def _backfill_outputs(data: bytes):
    """把远端产物落到受管 outputs 目录，主进程只认本地普通文件（nlink==1）。"""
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
        target_dir = os.path.join(OUTPUTS_DIR, subfolder) if subfolder else OUTPUTS_DIR
        target = os.path.join(target_dir, filename)
        if os.path.isfile(target):
            BACKFILLED.add(key)
            continue
        query = "/view?type=output&filename=" + urllib.parse.quote(filename)
        if subfolder:
            query += "&subfolder=" + urllib.parse.quote(subfolder)
        try:
            conn = http.client.HTTPConnection(UPSTREAM_HOST, UPSTREAM_PORT, timeout=300)
            conn.request("GET", query)
            resp = conn.getresponse()
            blob = resp.read()
            conn.close()
            if resp.status != 200 or not blob:
                ev("output.fetch_failed", {"filename": filename, "status": resp.status}, "warn")
                continue
            os.makedirs(target_dir, mode=0o700, exist_ok=True)
            # 临时文件放在 outputs 之外，避免破坏「命名空间内唯一文件」校验
            fd, tmp = tempfile.mkstemp(prefix=".h3-artifact-", dir=os.path.dirname(OUTPUTS_DIR))
            with os.fdopen(fd, "wb") as fh:
                fh.write(blob)
            os.chmod(tmp, 0o600)
            os.replace(tmp, target)
            BACKFILLED.add(key)
            STATS["backfilled"] += 1
            ev("output.backfilled", {"target": target, "bytes": len(blob),
                                     "sha8": hashlib.sha256(blob).hexdigest()[:8]})
        except Exception as e:
            ev("output.backfill_error", {"filename": filename, "err": str(e)}, "warn")



class Handler(BaseHTTPRequestHandler):

    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        pass   # 访问日志由 http.request 事件取代（原始 access log 不可解析，还会灌满文件）

    # ---- helpers -------------------------------------------------------
    def _read_body(self) -> bytes:
        n = int(self.headers.get("Content-Length") or 0)
        return self.rfile.read(n) if n else b""

    def _proxy(self, body: bytes):
        path = self.path.split("?")[0]
        conn = http.client.HTTPConnection(UPSTREAM_HOST, UPSTREAM_PORT, timeout=300)
        headers = {k: v for k, v in self.headers.items()
                   if k.lower() not in SIGNED_HEADERS and k.lower() not in ("host", "connection", "upgrade")}
        try:
            conn.request(self.command, self.path, body=body or None, headers=headers)
            resp = conn.getresponse()
            data = resp.read()
        except OSError as exc:
            STATS["upstream_errors"] += 1
            ev("upstream.error", {"method": self.command, "path": path, "err": str(exc),
                                  "upstream": f"{UPSTREAM_HOST}:{UPSTREAM_PORT}"}, "error")
            raise
        cls = _path_class(path)
        STATS["requests"] += 1
        STATS["last_path"], STATS["last_status"] = cls, resp.status
        if H3_DEBUG_DIR and self.command == "POST" and path == "/prompt":
            _dump(os.path.join(H3_DEBUG_DIR, "prompt.json"), body)
        if H3_DEBUG_DIR and self.command == "GET" and path.startswith("/history/"):
            _dump(os.path.join(H3_DEBUG_DIR, "history.json"), data)
        # 归一化必须与调试落盘解耦：关掉取证时契约照样要守
        if cls == "upload":
            raw = data
            data = _normalize_upload(data)
            if H3_DEBUG_DIR:
                _dump(os.path.join(H3_DEBUG_DIR, "upload_raw.json"), raw)
                _dump(os.path.join(H3_DEBUG_DIR, "upload.json"), data)
            STATS["uploads"] += 1
            if raw != data:
                ev("upload.normalized", {"status": resp.status,
                                         "dropped_keys": NORM.get("upload_dropped_keys"),
                                         "asset_dropped": NORM.get("upload_asset_dropped")})
        if self.command == "GET" and path.startswith("/history"):
            STATS["history_polls"] += 1
            raw = data
            data = _normalize_history(data)
            if raw != data:
                ev("history.normalized", {"dropped_keys": NORM.get("history_dropped_keys"),
                                          "bytes": len(raw) - len(data)})
        # 产物必须在主进程读到 completed 历史之前落到本地磁盘
        if self.command == "GET" and resp.status == 200 and self.path.split("?")[0].startswith("/history"):
            _backfill_outputs(data)
        if cls == "prompt":
            pid = None
            try:
                pid = json.loads(data).get("prompt_id")
            except Exception:
                pass
            STATS["prompts"] += 1
            STATS["last_prompt_id"] = pid
            ev("prompt.submitted" if resp.status == 200 else "prompt.rejected",
               {"prompt_id": pid, "status": resp.status}, "info" if resp.status == 200 else "error")
        ev("http.request", {"method": self.command, "path": cls, "status": resp.status,
                            "upstream": f"{UPSTREAM_HOST}:{UPSTREAM_PORT}"})
        self.send_response(resp.status, resp.reason)
        for k, v in resp.getheaders():
            if k.lower() in ("transfer-encoding", "connection", "content-length"):
                continue
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)
        conn.close()

    # ---- routes --------------------------------------------------------
    def _handle(self):
        path = self.path.split("?")[0]
        body = self._read_body()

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
            STATS["system_stats"] += 1
            conn = http.client.HTTPConnection(UPSTREAM_HOST, UPSTREAM_PORT, timeout=15)
            conn.request("GET", self.path)
            resp = conn.getresponse()
            data = rewrite_system_stats(resp.read())
            conn.close()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return

        self._proxy(body)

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
        s = SESSION
        # 转发 upgrade 请求（剥离签名头）
        upstream = socket.create_connection((UPSTREAM_HOST, UPSTREAM_PORT), timeout=15)
        lines = [f"{self.command} {self.path} HTTP/1.1"]
        for k, v in self.headers.items():
            if k.lower() in SIGNED_HEADERS or k.lower() in ("host",):
                continue
            if k.lower() == "connection":
                v = "Upgrade"
            lines.append(f"{k}: {v}")
        if not any(h.lower() == "host" for h in []):
            lines.insert(1, f"Host: {UPSTREAM_HOST}:{UPSTREAM_PORT}")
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
            upstream.sendall(rest)

        def pump(src, dst, label):
            total = 0
            try:
                while True:
                    data = src.recv(65536)
                    if not data:
                        break
                    dst.sendall(data)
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
    ev("start", {"pid": os.getpid(), "upstream": f"{UPSTREAM_HOST}:{UPSTREAM_PORT}",
                 "outputs": OUTPUTS_DIR, "debug_dir": H3_DEBUG_DIR,
                 # 主进程 spawn 时一定给 --output-directory；没有它就是我方手工/测试起的。
                 # ctl explain 靠这个标记把非生产事件从证据里剔除（手工 shim 会与受管实例抢同一个 local-h3）
                 "host_spawned": bool(OUTPUTS_DIR)})
    SESSION = read_bootstrap()
    ev("bootstrap", {"generation": SESSION["generation"], "instance": SESSION["instance"].hex()[:16]})
    nodes = fetch_nodes()
    ev("nodes.fetched", {"count": len(nodes)})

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
