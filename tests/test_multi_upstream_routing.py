#!/usr/bin/env python3
"""LibTV-DESIGN §11.1 —— 多实例选路与实例亲和。

三个带指纹的假上游（显存不同、队列长度不同、history 各自本地、产物只在跑它的那张卡上），
断言的是「这次请求落到哪个实例」：
  · prompt 选空闲且显存最松的
  · 选完即绑 client_id / prompt_id，后续 /history、/view、/ws、会话内请求都回同一实例
  · 输入素材必须存在于真正跑图的实例（撞名改名的实例要被选路滤掉）
  · shim 重启后亲和表仍在；真丢了就并发探测找回
猜错实例 = history 永远 pending、产物取不到，正是单上游假设下最容易踩的坑。
"""
from __future__ import annotations

import collections
import json
import os
import re
import socket
import stat
import sys
import tempfile
import threading
import time
import types
import http.client
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

# 测试事件绝不能进生产日志（explain 会把它们当生产证据）；必须在 import shim 之前设
_TMP = os.path.join(os.environ.get("TMPDIR", "/tmp"), "h3_test_logs")
os.environ.setdefault("H3_LOG_DIR", _TMP)
# 亲和表也不能落进受管 local-h3 —— 真 shim 重启后会把它当路由用
os.environ.setdefault("H3_ROUTE_FILE", os.path.join(_TMP, "h3_test_routes.json"))
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "runtime"))
import shim  # noqa: E402

ART = b"\x00\x00\x00 ftypisom" + b"k" * 2048
VRAM = 24 * 1024 ** 3


class _Upstream:
    """假 ComfyUI：/queue、/system_stats、/history[/<pid>]、/view、/upload/*、/prompt。

    history 与产物都是实例本地的 —— 只有真正跑过这张图的实例才答得出。
    图里引用的输入素材自己没有就回 400，让「选到没素材的实例」变成可断言的失败。
    """

    def __init__(self, name: str, vram_free: int, pending: int = 0, rename_upload: bool = False,
                 reject_prompt: bool = False):
        self.name, self.vram_free, self.pending, self.rename_upload = name, vram_free, pending, rename_upload
        self.object_info_unavailable = False
        self.reject_prompt = reject_prompt   # /prompt 直接掐断连接 = 该实例根本没建成作业
        self.hits = collections.Counter()
        self.graphs = []
        self.uploads, self.history, self.artifacts = set(), {}, {}
        self.last = None            # (subfolder, filename) 最近一次跑出来的产物坐标
        outer = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _json(self, obj, status: int = 200):
                blob = json.dumps(obj).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(blob)))
                self.end_headers()
                self.wfile.write(blob)

            def do_GET(self):
                p = urllib.parse.urlsplit(self.path)
                # shim 自己开的只读进度探针也走 GET /ws，但它不是「主进程的 /ws 隧道」——
                # 分开计数，否则「隧道到哪台」的判据会被探针污染成随机值
                key = "/ws/probe" if (p.path == "/ws" and "clientId=h3-probe" in (p.query or "")) else p.path
                outer.hits[key] += 1
                if p.path == "/object_info":
                    if outer.object_info_unavailable:
                        return self._json({"error": "unavailable"}, 503)
                    return self._json({name: {} for name in
                                       list(shim.REQUIRED_NODES) + [f"{outer.name}ExtraNode"]})
                if p.path == "/queue":
                    return self._json({"queue_running": [], "queue_pending": ["t"] * outer.pending})
                if p.path == "/system_stats":
                    return self._json({"system": {"os": "linux", "embedded_python": False,
                                                  "pytorch_version": "2.7.0"},
                                       "devices": [{"type": "cuda", "name": f"cuda:0 {outer.name}",
                                                    "index": 0, "vram_total": VRAM,
                                                    "vram_free": outer.vram_free}]})
                if p.path == "/history":
                    return self._json(outer.history)
                if p.path.startswith("/history/"):
                    pid = urllib.parse.unquote(p.path[len("/history/"):])
                    return self._json({k: v for k, v in outer.history.items() if k == pid})
                if p.path == "/view":
                    q = urllib.parse.parse_qs(p.query)
                    fn = (q.get("filename") or [""])[0]
                    if fn in outer.artifacts:
                        blob = outer.artifacts[fn]
                        self.send_response(200)
                        self.send_header("Content-Length", str(len(blob)))
                        self.end_headers()
                        self.wfile.write(blob)
                        return
                    return self._json({"error": "not found"}, 404)
                return self._json({}, 404)

            def do_POST(self):
                p = urllib.parse.urlsplit(self.path)
                outer.hits[p.path] += 1
                n = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(n) if n else b""
                if p.path == "/prompt":
                    if outer.reject_prompt:
                        # 外层 do_POST 已读完 body；close_connection=True 让 finish() 发 EOF 关连接，
                        # 对端拿到干净的 RemoteDisconnected（= 该实例没建成作业）。
                        self.close_connection = True
                        return
                    if getattr(outer, "prompt_body", None) is not None:
                        raw = outer.prompt_body      # 非 JSON 响应：同样算「已应答」，不许重投
                        self.send_response(200)
                        self.send_header("Content-Type", "text/html")
                        self.send_header("Content-Length", str(len(raw)))
                        self.end_headers()
                        self.wfile.write(raw)
                        return
                    obj = json.loads(body.decode("utf-8"))
                    need = {v for node in (obj.get("prompt") or {}).values()
                            if node.get("class_type") in ("LoadImage", "LoadVideo", "LoadAudio")
                            for v in (node.get("inputs") or {}).values()
                            if isinstance(v, str) and "." in v}
                    if not need <= outer.uploads:
                        return self._json({"error": {"message": f"missing {sorted(need - outer.uploads)}"}}, 400)
                    outer.graphs.append(obj)
                    prefix = ((obj.get("prompt") or {}).get("92", {}).get("inputs") or {}).get(
                        "filename_prefix", "ns/video")
                    sub = prefix.split("/")[0]
                    fn = f"video_{len(outer.graphs):05d}_.mp4"
                    pid = f"{outer.name}-pid-{len(outer.graphs)}"
                    outer.artifacts[fn] = ART
                    # 原生 ComfyUI 多带 id/metadata，顺带验证归一化与路由能共存
                    outer.history[pid] = {"outputs": {"92": {"images": [
                        {"filename": fn, "subfolder": sub, "type": "output",
                         "id": 7, "metadata": {"video_width": 1280}}]}},
                        "status": {"status_str": "success", "completed": True}}
                    outer.last = (sub, fn)
                    return self._json({"prompt_id": pid, "number": len(outer.graphs), "node_errors": {}})
                if p.path.startswith("/upload/"):
                    m = re.search(rb'filename="([^"]*)"', body)
                    want = m.group(1).decode() if m else "unnamed.png"
                    got = want
                    if outer.rename_upload and want in outer.uploads:
                        got = re.sub(r"\.[^.]+$", "_0001.", want) + want.rsplit(".", 1)[-1]
                    outer.uploads.add(got)
                    return self._json({"name": got, "subfolder": "", "type": "input",
                                       "url": f"/view?filename={got}"})
                return self._json({}, 404)

        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.host, self.port = self.srv.server_address
        self.key = f"{self.host}:{self.port}"
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def close(self):
        self.srv.shutdown()
        self.srv.server_close()


def graph(client_id: str, image: str = None, prefix: str = "ns/video") -> dict:
    nodes = {"92": {"class_type": "SaveVideo", "inputs": {"filename_prefix": prefix, "video": ["91", 0]}},
             "91": {"class_type": "CreateVideo", "inputs": {"images": ["90", 0]}},
             "90": {"class_type": "CreateVideo", "inputs": {}}}
    if image:
        nodes["90"] = {"class_type": "LoadImage", "inputs": {"image": image}}
    return {"client_id": client_id, "prompt": nodes}


def multipart(filename: str, blob: bytes = b"png") -> tuple:
    bd = "----h3test"
    body = (f"--{bd}\r\nContent-Disposition: form-data; name=\"image\"; filename=\"{filename}\"\r\n"
            f"Content-Type: image/png\r\n\r\n").encode() + blob + f"\r\n--{bd}--\r\n".encode()
    return body, f"multipart/form-data; boundary={bd}"


def _fast_roundtrip(self, u, body: bytes):
    """替掉生产 _roundtrip：只把超时从 300 s 压到 10 s，剥签名头等语义原样保留。"""
    conn = http.client.HTTPConnection(u[0], u[1], timeout=10)
    try:
        headers = {k: v for k, v in self.headers.items()
                   if k.lower() not in shim.SIGNED_HEADERS
                   and k.lower() not in ("host", "connection", "upgrade")}
        conn.request(self.command, self.path, body=body or None, headers=headers)
        resp = conn.getresponse()
        return resp.status, resp.reason, resp.getheaders(), resp.read()
    finally:
        conn.close()


def _raise_roundtrip(self, u, body: bytes):
    """假上游 close 之后，生产 http.client 看到的是干净的 RemoteDisconnected（不是 OSError），
    且发生在读响应阶段 —— 这里按 (host, port) 精确命中 reject_prompt 的那台才抛。"""
    for up in _RAISE_TARGETS.get("ups", ()):
        if (up.host, up.port) == tuple(u):
            up.hits["/prompt"] += 1   # 真上游会先收到请求再挂；计数让「重投几次」可断言
            raise http.client.RemoteDisconnected("Remote end closed connection without response")
    return _fast_roundtrip(self, u, body)


_RAISE_TARGETS: dict = {}


def _raiser(ups):
    """reject_prompt 用例专用：只掐指定实例，其余走 _fast_roundtrip 正常应答。"""
    def rt(self, u, body):
        return _raise_roundtrip(self, u, body)
    return rt


class _Case:
    """三个假上游 + 在进程内起一份真 shim.Handler；退出即还原 shim 全局。"""

    def __init__(self, ups, policy: str = "vram_free", extra=(), capture_events: bool = False,
                 roundtrip=None):
        self.ups = ups
        self.events: list[dict] = []
        self.real_ev = shim.ev
        if capture_events:
            shim.ev = lambda msg, data=None, lvl="info": self.events.append(
                {"msg": msg, "data": data or {}, "lvl": lvl})
        self.root = tempfile.mkdtemp(prefix="h3-route-")
        _RAISE_TARGETS["ups"] = []   # 默认不掐任何实例
        self.outputs = os.path.join(self.root, "outputs")
        os.makedirs(self.outputs, mode=0o700)
        self.saved = (shim.UPSTREAM_HOST, shim.UPSTREAM_PORT, tuple(shim.EXTRA_UPSTREAMS),
                      shim.UPSTREAM_POLICY, shim.ROUTE_FILE, shim.NODES_FILE, shim.OUTPUTS_DIR,
                      shim.BACKFILLED, shim.H3_DEBUG_DIR, dict(shim.STATE), dict(shim._PROBE),
                      getattr(shim.Handler, "_roundtrip", None))
        shim.UPSTREAM_HOST, shim.UPSTREAM_PORT = ups[0].host, ups[0].port
        shim.EXTRA_UPSTREAMS = [(u.host, u.port) for u in ups[1:]] + list(extra)
        shim.UPSTREAM_POLICY = policy
        shim.ROUTE_FILE = os.path.join(self.root, "shim-routes.json")
        shim.NODES_FILE = os.path.join(self.root, "shim-nodes.json")
        shim.OUTPUTS_DIR = self.outputs
        shim.BACKFILLED = set()
        # 绝不覆盖 /tmp/h3_probe 里的契约 fixture（那批远端真响应不可伪造）
        shim.H3_DEBUG_DIR = None
        shim.STATE.update({"prompts": {}, "clients": {}, "artifacts": {}, "assets": {},
                           "graphs": {}, "last_sig": "", "backfilled": []})
        shim._PROBE.update({"ts": 0.0, "data": {}})
        # upstream.error 计数在多个用例间会累积，捕获事件时清零保证断言只看本用例
        shim.STATS["upstream_errors"] = 0
        # 生产 _roundtrip 对上游有 300 s 超时；测试里慢/挂死的假上游不能真等那么久。
        # reject_prompt 用例还要把「假上游 close」翻译成生产会看到的 RemoteDisconnected，
        # 否则 BaseHTTPRequestHandler 会把它吞成 ConnectionResetError 冒到 accept 循环。
        shim.Handler._roundtrip = roundtrip or _fast_roundtrip
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), shim.Handler)
        self.port = self.srv.server_address[1]
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    # --- 打请求 -------------------------------------------------------
    def _io(self, method: str, path: str, data: bytes = None, ctype: str = "application/json",
           timeout: float = 20.0):
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}", data=data, method=method)
        if data is not None:
            req.add_header("Content-Type", ctype)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.status, r.read()
        except urllib.error.HTTPError as e:
            return e.code, e.read()

    def get(self, path: str):
        return self._io("GET", path)

    def post_json(self, path: str, obj: dict):
        return self._io("POST", path, json.dumps(obj).encode("utf-8"))

    def upload(self, filename: str):
        body, ctype = multipart(filename)
        return self._io("POST", "/upload/image", body, ctype)

    def submit(self, client_id: str, image: str = None, prefix: str = "ns/video"):
        status, data = self.post_json("/prompt", graph(client_id, image, prefix))
        return status, json.loads(data.decode("utf-8")).get("prompt_id")

    def hit(self, path: str) -> list:
        """每个假上游收到该路径请求的次数，按集群顺序。"""
        return [u.hits[path] for u in self.ups]

    def hitp(self, prefix: str) -> list:
        """同上，但按前缀汇总（/history/<pid> 这类带参数的路径）。"""
        return [sum(v for k, v in u.hits.items() if k.startswith(prefix)) for u in self.ups]

    def ws(self, client_id: str) -> None:
        """模拟 /ws 升级：只关心它被隧道到哪个实例（不真跑 WS 帧）。"""
        s = socket.create_connection(("127.0.0.1", self.port), timeout=10)
        s.sendall(f"GET /ws?clientId={client_id} HTTP/1.1\r\nHost: 127.0.0.1:{self.port}\r\n"
                  "Upgrade: websocket\r\nConnection: Upgrade\r\n"
                  "Sec-WebSocket-Key: AAAA\r\nSec-WebSocket-Version: 13\r\n\r\n".encode())
        try:
            s.recv(4096)
        except OSError:
            pass
        s.close()

    def close(self):
        shim.ev = self.real_ev
        (shim.UPSTREAM_HOST, shim.UPSTREAM_PORT, extra, shim.UPSTREAM_POLICY,
         shim.ROUTE_FILE, shim.NODES_FILE, shim.OUTPUTS_DIR,
         shim.BACKFILLED, shim.H3_DEBUG_DIR, state, probe, roundtrip) = self.saved
        shim.Handler._roundtrip = roundtrip
        self.srv.shutdown()
        self.srv.server_close()
        (shim.UPSTREAM_HOST, shim.UPSTREAM_PORT, extra, shim.UPSTREAM_POLICY,
         shim.ROUTE_FILE, shim.NODES_FILE, shim.OUTPUTS_DIR, shim.BACKFILLED,
         shim.H3_DEBUG_DIR, state, probe, _rt) = self.saved
        shim.EXTRA_UPSTREAMS = list(extra)
        shim.STATE.update(state)
        shim._PROBE.update(probe)
        for u in self.ups:
            u.close()


def with_case(fn, policy: str = "vram_free", extra=(), capture_events: bool = False,
              roundtrip=None):
    # A 忙（2 个排队）；B 闲但只剩 4 GB；C 闲且最松 → vram_free 应当选 C
    ups = [_Upstream("A", vram_free=22 * 1024 ** 3, pending=2),
           _Upstream("B", vram_free=4 * 1024 ** 3),
           _Upstream("C", vram_free=20 * 1024 ** 3)]
    c = _Case(ups, policy, extra, capture_events, roundtrip)
    try:
        fn(c, ups)
    finally:
        c.close()


# ---------------------------------------------------------------------------
def test_debug_dir_is_disabled_until_sidecar_explicitly_enables_it():
    saved = (shim.UPSTREAM_HOST, shim.UPSTREAM_PORT, tuple(shim.EXTRA_UPSTREAMS),
             shim.UPSTREAM_POLICY, shim.UPSTREAM_CONFIG, shim.H3_DEBUG_DIR)
    try:
        with tempfile.TemporaryDirectory(prefix="h3-debug-config-") as root:
            cfg_path = os.path.join(root, "shim-upstream.json")
            shim.UPSTREAM_CONFIG = os.path.join(root, "missing.json")
            shim.H3_DEBUG_DIR = "/tmp/leaky-debug-default"
            shim._apply_upstream_config()
            assert shim.H3_DEBUG_DIR is None, "没有 sidecar 时必须关闭"

            shim.UPSTREAM_CONFIG = cfg_path
            debug_dir = os.path.join(root, "probe")
            cases = ((debug_dir, debug_dir), (None, None), ("", None), (123, None))
            for configured, expected in cases:
                with open(cfg_path, "w", encoding="utf-8") as fh:
                    json.dump({"host": "127.0.0.1", "port": 8000,
                               "debug_dir": configured}, fh)
                shim._apply_upstream_config()
                assert shim.H3_DEBUG_DIR == expected, configured
    finally:
        (shim.UPSTREAM_HOST, shim.UPSTREAM_PORT, extra, shim.UPSTREAM_POLICY,
         shim.UPSTREAM_CONFIG, shim.H3_DEBUG_DIR) = saved
        shim.EXTRA_UPSTREAMS = list(extra)


def test_cluster_shape_keeps_primary_first():
    def check(c, ups):
        assert shim.cluster() == [(u.host, u.port) for u in ups], shim.cluster()
        assert shim._key(shim.cluster()[0]) == ups[0].key
    with_case(check)


def test_prompt_prefers_idle_then_free_vram():
    def check(c, ups):
        status, pid = c.submit("client-1")
        assert status == 200 and pid
        assert [u.hits["/prompt"] for u in ups] == [0, 0, 1], "忙卡/紧卡不该被选"
        assert shim.find_prompt(pid) == (ups[2].host, ups[2].port)
    with_case(check)


def test_client_affinity_beats_policy():
    def check(c, ups):
        _, pid1 = c.submit("client-1")
        assert pid1.startswith("C-")
        ups[2].pending = 5                      # C 现在最忙，B 反而最松
        ups[1].vram_free = 23 * 1024 ** 3
        shim._PROBE.update({"ts": 0.0, "data": {}})   # 越过 TTL，让策略重新看一次
        status, pid2 = c.submit("client-1")
        assert status == 200 and pid2.startswith("C-"), "同一会话必须回到同一实例（/ws 在那儿）"
        assert [u.hits["/prompt"] for u in ups] == [0, 0, 2]
    with_case(check)


def test_ws_and_session_requests_follow_client_binding():
    def check(c, ups):
        c.ws("client-9")                        # 先开 /ws：这里是亲和的起点
        bound = shim.find_client("client-9")
        assert bound in [(u.host, u.port) for u in ups]
        idx = [i for i, u in enumerate(ups) if (u.host, u.port) == bound][0]
        status, pid = c.submit("client-9")
        assert status == 200 and [u.hits["/prompt"] for u in ups][idx] == 1
        assert c.hit("/ws")[idx] == 1 and sum(c.hit("/ws")) == 1, "/ws 隧道到了别的实例"
        # 提交后 shim 要为这张 prompt 开一条只读进度探针，且必须打在跑它的那台
        deadline = time.time() + 3.0
        while time.time() < deadline and sum(c.hit("/ws/probe")) == 0:
            time.sleep(0.05)
        assert c.hit("/ws/probe")[idx] == 1 and sum(c.hit("/ws/probe")) == 1, \
            "探针跑偏 = 采到的进度不是这张图的"
        c.get("/object_info?clientId=client-9")
        assert sum(c.hit("/object_info")) == 1 and c.hit("/object_info")[idx] == 1, "会话内请求跑偏"
    with_case(check)


def test_history_returns_to_the_running_instance():
    def check(c, ups):
        _, pid = c.submit("client-1")
        before = c.hitp("/history/")
        status, data = c.get("/history/" + urllib.parse.quote(pid))
        assert status == 200
        hist = json.loads(data.decode("utf-8"))
        assert list(hist) == [pid], "顶层键必须恰好是该 prompt"
        item = hist[pid]["outputs"]["92"]["images"][0]
        assert set(item) == {"filename", "subfolder", "type"}, "归一化要和路由共存"
        after = c.hitp("/history/")
        assert after == [before[0], before[1], before[2] + 1], "猜错实例 = 任务永远 pending"
    with_case(check)


def test_debug_history_files_are_separated_by_prompt_id():
    def check(c, ups):
        debug_dir = os.path.join(c.root, "probe")
        os.makedirs(debug_dir)
        shim.H3_DEBUG_DIR = debug_dir
        _, pid1 = c.submit("debug-client", prefix="nsA/video")
        _, pid2 = c.submit("debug-client", prefix="nsB/video")
        for pid in (pid1, pid1, pid2):
            status, _data = c.get("/history/" + urllib.parse.quote(pid))
            assert status == 200

        names = sorted(n for n in os.listdir(debug_dir) if n.startswith("history-"))
        assert names == [f"history-{pid1}.json", f"history-{pid2}.json"], names
        for pid in (pid1, pid2):
            with open(os.path.join(debug_dir, f"history-{pid}.json"), encoding="utf-8") as fh:
                assert list(json.load(fh)) == [pid]
        assert not os.path.exists(os.path.join(debug_dir, "history.json"))

    with_case(check)


def test_affinity_survives_shim_restart():
    def check(c, ups):
        _, pid = c.submit("client-1")
        assert os.path.isfile(shim.ROUTE_FILE), "亲和必须落盘"
        saved_bf = set(shim.BACKFILLED)
        shim.STATE.update({"prompts": {}, "clients": {}, "artifacts": {}, "assets": {}})
        shim.BACKFILLED = set()
        shim._load_state()                      # 等价于新进程
        assert shim.find_prompt(pid) == (ups[2].host, ups[2].port)
        assert shim.BACKFILLED == saved_bf
        before = c.hitp("/history/")
        status, _data = c.get("/history/" + urllib.parse.quote(pid))
        assert status == 200
        assert c.hitp("/history/")[2] == before[2] + 1 and c.hitp("/history/")[0] == before[0]
    with_case(check)


def test_history_probe_recovers_lost_affinity():
    def check(c, ups):
        _, pid = c.submit("client-1")
        shim.STATE.update({"prompts": {}, "clients": {}, "artifacts": {}, "assets": {}})
        shim.ROUTE_FILE = os.path.join(c.root, "gone.json")   # 表也回不来（换机 / 被清）
        status, data = c.get("/history/" + urllib.parse.quote(pid))
        assert status == 200 and pid in json.loads(data.decode("utf-8"))
        assert c.hitp("/history/") == [1, 1, 2], "未命中必须并发探每个实例"
        assert shim.find_prompt(pid) == (ups[2].host, ups[2].port), "探到就该记住"
    with_case(check)


def test_view_falls_back_to_the_instance_holding_the_file():
    def check(c, ups):
        _, pid = c.submit("client-1")
        c.get("/history/" + urllib.parse.quote(pid))          # 顺带把产物坐标绑到 C
        sub, fn = ups[2].last
        before = c.hit("/view")
        status, blob = c.get(f"/view?type=output&filename={fn}&subfolder={sub}")
        assert status == 200 and blob == ART
        assert c.hit("/view")[2] == before[2] + 1 and c.hit("/view")[0] == before[0]
        # 亲和丢了：先撞错的实例（B 此刻显存最松，但它没有这个文件），再轮询补一次
        shim.STATE.update({"artifacts": {}})
        ups[1].vram_free = 23 * 1024 ** 3
        shim._PROBE.update({"ts": 0.0, "data": {}})
        before = c.hit("/view")
        status, blob = c.get(f"/view?type=output&filename={fn}&subfolder={sub}")
        assert status == 200 and blob == ART, "产物只在一张卡上，404 不该直接回给主进程"
        assert c.hit("/view") == [before[0] + 1, before[1] + 1, before[2] + 1], \
            "先撞 B（显存最松但没该文件），再探 A，最后在 C 取到"
        assert shim.find_artifact(sub, fn) == (ups[2].host, ups[2].port)
    with_case(check)


def test_backfill_pulls_artifact_from_running_instance():
    def check(c, ups):
        _, pid = c.submit("client-1")
        c.get("/history/" + urllib.parse.quote(pid))
        sub, fn = ups[2].last
        t = os.path.join(c.outputs, sub, fn)
        assert open(t, "rb").read() == ART
        assert stat.S_IMODE(os.stat(t).st_mode) == 0o600 and os.stat(t).st_nlink == 1
        assert c.hit("/view")[2] == 1 and c.hit("/view")[0] == 0 and c.hit("/view")[1] == 0, \
            "产物只存在于跑它的那张卡，别去别处拉"
        assert shim.find_artifact(sub, fn) == (ups[2].host, ups[2].port)
    with_case(check)


def test_upload_fans_out_to_every_instance():
    def check(c, ups):
        status, data = c.upload("h3-in.png")
        assert status == 200
        assert json.loads(data.decode("utf-8"))["name"] == "h3-in.png"
        assert [u.hits["/upload/image"] for u in ups] == [1, 1, 1], "素材必须每张卡都有"
        assert all("h3-in.png" in u.uploads for u in ups)
        assert sorted(shim.STATE["assets"]["h3-in.png"]) == sorted(u.key for u in ups)
    with_case(check)


def test_renamed_upload_excludes_that_instance():
    def check(c, ups):
        # C 上已经有同名文件 → 这次上传在 C 被静默改名，C 其实没有 h3-in.png 这张图
        ups[2].uploads = {"h3-in.png"}
        ups[2].rename_upload = True
        assert c.upload("h3-in.png")[0] == 200
        assert "h3-in_0001.png" in ups[2].uploads and "h3-in_0001.png" not in ups[0].uploads
        assert shim.STATE["assets"]["h3-in.png"] == [ups[0].key, ups[1].key]
        status, pid = c.submit("client-7", image="h3-in.png")
        assert status == 200, "选到没这张图的实例会被上游 400"
        # 不看素材归属时 C 显存最松会被选中；滤掉 C 后只剩 B（A 在忙）
        assert pid.startswith("B-"), f"最松的 C 其实没有这张图：{pid}"
        assert ups[2].hits["/prompt"] == 0
    with_case(check)


def test_fixed_policy_pins_primary_and_probes_nothing():
    def check(c, ups):
        status, pid = c.submit("client-1")
        assert status == 200 and pid.startswith("A-")
        assert [u.hits["/prompt"] for u in ups] == [1, 0, 0]
        assert sum(c.hit("/queue")) == 0 and c.hit("/system_stats")[1:] == [0, 0], \
            "fixed 不该产生探测流量"
    with_case(check, policy="fixed")


def test_unreachable_instance_is_skipped():
    def check(c, ups):
        with socket.socket() as dead:
            dead.bind(("127.0.0.1", 0))
            dead_port = dead.getsockname()[1]   # 绑过但没 listen → 连接被拒
        shim.EXTRA_UPSTREAMS = [(u.host, u.port) for u in ups] + [("127.0.0.1", dead_port)]
        shim._PROBE.update({"ts": 0.0, "data": {}})
        status, pid = c.submit("client-1")
        assert status == 200 and pid, "一路挂了不该把整次提交带走"
        assert shim._key(shim.find_prompt(pid)) != f"127.0.0.1:{dead_port}"
    with_case(check)


def test_probe_is_cached_across_polls():
    def check(c, ups):
        for _ in range(3):
            shim._pick(reason="")
        assert all(h == 1 for h in c.hit("/queue")), c.hit("/queue")
        shim._probe(force=True)
        assert all(h == 2 for h in c.hit("/queue")), "force 必须真的重新探"
    with_case(check)


def test_system_stats_still_rewrites_only_four_fields():
    def check(c, ups):
        status, data = c.get("/system_stats")
        assert status == 200
        d = json.loads(data.decode("utf-8"))
        assert d["system"]["os"] == "win32" and d["system"]["embedded_python"] is True
        assert d["system"]["pytorch_version"] == "2.13.0+cu130"
        dev = d["devices"][0]
        assert dev["type"] == "cuda" and dev["vram_total"] > 0
        assert dev["name"].startswith("cuda:0 "), "设备名保留真实上游的，便于观察"
    with_case(check)


def test_bare_history_aggregates_all_instances():
    def check(c, ups):
        done = {"status_str": "success", "completed": True}
        ups[0].history["pid-A"] = {"outputs": {}, "status": done}
        ups[1].history["pid-B"] = {"outputs": {}, "status": done}
        status, data = c.get("/history")
        hist = json.loads(data.decode("utf-8"))
        assert status == 200 and {"pid-A", "pid-B"} <= set(hist), "裸 /history 只看得到一张卡"
        assert shim.find_prompt("pid-A") == (ups[0].host, ups[0].port)
        assert shim.find_prompt("pid-B") == (ups[1].host, ups[1].port)
    with_case(check)


def test_two_concurrent_attempts_keep_their_own_instance():
    """§11.2：两个 attempt 同时在飞 —— 台账、路由、回写必须互不串。"""
    def check(c, ups):
        _, pa = c.submit("client-1", prefix="nsA/video")        # → C（空闲且最松）
        assert ups[2].hits["/prompt"] == 1 and ups[0].last is None
        ups[2].pending = 2                                      # C 上排起了（> STICKY_MAX_QUEUE）
        shim._PROBE.update({"ts": 0.0, "data": {}})
        _, pb = c.submit("client-2", prefix="nsB/video")        # sticky 的逃生阀生效：C 忙、A 忙 → 只能 B
        assert ups[1].hits["/prompt"] == 1 and ups[0].hits["/prompt"] == 0
        assert pa != pb and shim.find_prompt(pa) == (ups[2].host, ups[2].port)
        assert shim.find_prompt(pb) == (ups[1].host, ups[1].port)
        sub_a, fn_a = ups[2].last
        sub_b, fn_b = ups[1].last
        assert (sub_a, sub_b) == ("nsA", "nsB"), "命名空间按 attempt 分，落盘才不会互踩"
        ups[1].artifacts[fn_b] = b"B-card"          # 两张卡的产物字节可分辨
        for pid in (pa, pb):
            c.get("/history/" + urllib.parse.quote(pid))
        assert c.hitp("/history/") == [0, 1, 1], "各自的 history 只回到跑它的那张卡"
        assert open(os.path.join(c.outputs, "nsA", fn_a), "rb").read() == ART
        assert open(os.path.join(c.outputs, "nsB", fn_b), "rb").read() == b"B-card", \
            "产物必须从自己那张卡取，别处同名文件会张冠李戴"
        assert c.hit("/view") == [0, 1, 1]
        assert [len(os.listdir(os.path.join(c.outputs, d))) for d in ("nsA", "nsB")] == [1, 1]
        assert shim.find_artifact("nsA", fn_a) == (ups[2].host, ups[2].port)
        assert shim.find_artifact("nsB", fn_b) == (ups[1].host, ups[1].port)
        # 会话内的请求按各自 client 分流，不会都堆到「当前最优」那张卡
        assert c.get("/view?type=output&filename=nope.mp4")[0] == 404
        c.ws("client-1")
        assert shim.find_client("client-1") == (ups[2].host, ups[2].port)
    with_case(check)


def test_concurrent_polls_backfill_the_namespace_once():
    """§11.2：主进程一轮轮询可能同时在飞多个 handler —— 命名空间里只能有一份成品。"""
    def check(c, ups):
        _, pid = c.submit("client-1")
        sub, fn = ups[2].last
        path = "/history/" + urllib.parse.quote(pid)
        th = [threading.Thread(target=c.get, args=(path,)) for _ in range(8)]
        for t in th:
            t.start()
        for t in th:
            t.join(30)
        d = os.path.join(c.outputs, sub)
        assert os.listdir(d) == [fn], f"并发轮询留下多余文件：{sorted(os.listdir(d))}"
        st = os.stat(os.path.join(d, fn))
        assert stat.S_IMODE(st.st_mode) == 0o600 and st.st_nlink == 1
        assert c.hit("/view")[2] <= 2, "per-命名空间锁 + BACKFILLED 必须把 8 次并发压成一两次取件"
        junk = [n for n in os.listdir(c.root) if n.startswith(".h3-artifact-")]
        junk += [n for n in os.listdir(c.outputs) if n.startswith(".h3-artifact-")]
        assert not junk, f"临时文件必须建在 outputs/ 之外并原子改名：{junk}"
    with_case(check)


def test_same_workflow_prefers_the_card_that_already_has_the_weights():
    """同流同卡：权重已经热的那台优先，哪怕别处显存更松。"""
    def check(c, ups):
        _, pa = c.submit("client-1", prefix="nsA/video")            # → C（空闲且最松）
        assert ups[2].hits["/prompt"] == 1
        # 换 attempt（新 client_id）、换命名空间、换提示词/seed：工作流签名不变
        ups[1].vram_free = 23 * 1024 ** 3                           # B 现在显存最多
        shim._PROBE.update({"ts": 0.0, "data": {}})
        _, pb = c.submit("client-2", prefix="nsB/video")
        assert pa != pb
        assert ups[2].hits["/prompt"] == 2 and ups[1].hits["/prompt"] == 0, \
            "同一个工作流该留在跑过它的那张卡上（省一次冷加载）"
        # /ws 比 /prompt 先到、且它绑的 client 会被 /prompt 硬继承 → 热卡偏好必须在 /ws 就生效，
        # 否则 ws 与 prompt 落在两台，进度事件就丢了
        c.ws("client-3")
        assert shim.find_client("client-3") == (ups[2].host, ups[2].port)
    with_case(check)


def test_sticky_gives_way_when_that_card_is_queued():
    """热卡排起长队就别再粘：sticky 只值一次权重加载，不值排队。"""
    def check(c, ups):
        c.submit("client-1", prefix="nsA/video")                    # → C
        ups[2].pending = 5                                          # C 上排了 5 个
        shim._PROBE.update({"ts": 0.0, "data": {}})
        c.submit("client-2", prefix="nsB/video")
        assert ups[2].hits["/prompt"] == 1, "排队超过 STICKY_MAX_QUEUE 就不该再粘"
        assert ups[1].hits["/prompt"] == 1                          # A 忙、C 忙 → 只剩 B
    with_case(check)


def test_workflow_signature_ignores_everything_but_the_weights():
    """签名相同 ≈ 要加载的权重相同：文本 / seed / 命名空间都不该改变它，节点类型和模型名才该。"""
    g1 = graph("c1", prefix="nsA/video")
    g2 = graph("c2", prefix="nsB/video")
    g2["prompt"]["90"] = {"class_type": "CreateVideo", "inputs": {"text": "另一段提示词", "seed": 7}}
    assert shim.workflow_signature(g1) == shim.workflow_signature(g2), "换个提示词就不热了 = sticky 永不命中"
    g3 = graph("c3")
    g3["prompt"]["90"] = {"class_type": "LoadImage", "inputs": {"image": "a.png"}}
    assert shim.workflow_signature(g3) != shim.workflow_signature(g1)
    g4 = graph("c4")
    g4["prompt"]["90"] = {"class_type": "CreateVideo", "inputs": {"unet_name": "wan22.safetensors"}}
    assert shim.workflow_signature(g4) != shim.workflow_signature(g1)
    assert shim.workflow_signature({"client_id": "x"}) == ""


def test_node_cache_hit_skips_object_info():
    def check(c, ups):
        nodes = shim.fetch_nodes()
        assert shim.NODES_SOURCE == "upstream"
        assert nodes == sorted(set(nodes)) and "AExtraNode" in nodes
        assert all(n in nodes for n in shim.REQUIRED_NODES)
        assert [u.hits["/object_info"] for u in ups] == [1, 0, 0]
        assert stat.S_IMODE(os.stat(shim.NODES_FILE).st_mode) == 0o600
        with open(shim.NODES_FILE, encoding="utf-8") as fh:
            raw = json.load(fh)
        assert raw["fingerprint"] == shim._nodes_fingerprint()
        assert raw["nodes"] == nodes

        assert shim.fetch_nodes() == nodes
        assert shim.NODES_SOURCE == "cache"
        assert [u.hits["/object_info"] for u in ups] == [1, 0, 0], "新鲜缓存不该再拉 1403 节点"
    with_case(check)


def test_expired_and_corrupt_node_cache_are_refreshed():
    def check(c, ups):
        first = shim.fetch_nodes()
        with open(shim.NODES_FILE, encoding="utf-8") as fh:
            raw = json.load(fh)
        raw["fetched_at"] = 1
        with open(shim.NODES_FILE, "w", encoding="utf-8") as fh:
            json.dump(raw, fh)
        assert shim.fetch_nodes() == first
        assert shim.NODES_SOURCE == "upstream"
        assert ups[0].hits["/object_info"] == 2, "过期但可刷新时不能继续用旧列表"

        with open(shim.NODES_FILE, "w", encoding="utf-8") as fh:
            fh.write("{not-json")
        assert shim.fetch_nodes() == first
        assert shim.NODES_SOURCE == "upstream"
        assert ups[0].hits["/object_info"] == 3, "损坏缓存必须回源并修复"
    with_case(check)


def test_node_cache_fingerprint_mismatch_forces_refresh():
    def check(c, ups):
        first = shim.fetch_nodes()
        shim.EXTRA_UPSTREAMS = []                  # 模拟 sidecar 换了上游集群
        assert shim.fetch_nodes() == first
        assert ups[0].hits["/object_info"] == 2
        with open(shim.NODES_FILE, encoding="utf-8") as fh:
            assert json.load(fh)["fingerprint"] == shim._nodes_fingerprint()
    with_case(check)


def test_expired_node_cache_is_stale_fallback_when_cluster_is_down():
    def check(c, ups):
        first = shim.fetch_nodes()
        with open(shim.NODES_FILE, encoding="utf-8") as fh:
            raw = json.load(fh)
        raw["fetched_at"] = 1
        with open(shim.NODES_FILE, "w", encoding="utf-8") as fh:
            json.dump(raw, fh)
        for u in ups:
            u.object_info_unavailable = True
        assert shim.fetch_nodes() == first
        assert shim.NODES_SOURCE == "stale-cache"
        assert [u.hits["/object_info"] for u in ups] == [2, 1, 1], \
            "首轮只问 A；过期刷新时三台都失败后才允许用旧缓存"
    with_case(check)


def test_fingerprint_mismatch_never_uses_stale_nodes_from_another_cluster():
    def check(c, ups):
        shim.fetch_nodes()
        shim.EXTRA_UPSTREAMS = []
        ups[0].object_info_unavailable = True
        nodes = shim.fetch_nodes()
        assert shim.NODES_SOURCE == "required-fallback"
        assert nodes == sorted(shim.REQUIRED_NODES)
        assert "AExtraNode" not in nodes
    with_case(check)


# ------------------------------------------------- ③ 段的进度来源（/ws 只读旁路与探针）
def _frame(**kw) -> bytes:
    """真帧形态：json.dumps 默认分隔符，冒号/逗号后带空格（写死紧凑形式永不命中）。"""
    return json.dumps(kw).encode()


class _WsCase:
    """把事件流接进内存、STATS 用后还原；旁路的判定要能断言，又不能污染生产日志。"""

    def __init__(self):
        self.events: list[dict] = []
        self.saved = dict(shim.STATS)
        self.real_ev = shim.ev

    def __enter__(self):
        shim.ev = lambda msg, data=None, lvl="info": self.events.append(
            {"msg": msg, "data": data or {}, "lvl": lvl})
        return self

    def __exit__(self, *a):
        shim.ev = self.real_ev
        shim.STATS.clear()
        shim.STATS.update(self.saved)

    def msgs(self, prefix="remote."):
        return [e for e in self.events if e["msg"].startswith(prefix)]


def test_ws_side_channel_throttles_events_but_keeps_counts():
    with _WsCase() as c:
        st = {"prog_at": 0.0, "node": "", "qr": None, "err": False, "n": 0}
        for i in range(1, 21):
            shim._ws_note(_frame(type="progress", data={"value": i, "max": 20, "prompt_id": "p"}), st)
        assert len(c.msgs("remote.progress")) == 1, "20 步不该变成 20 行日志"
        assert (shim.STATS["remote_value"], shim.STATS["remote_max"]) == (20, 20), \
            "事件被节流，计数仍要更新（心跳顺带带出去）"
        st["prog_at"] = 0.0                      # 模拟节流窗口已过
        shim._ws_note(_frame(type="progress", data={"value": 20, "max": 20, "prompt_id": "p"}), st)
        assert len(c.msgs("remote.progress")) == 2


def test_ws_side_channel_takes_the_last_frame_in_a_burst():
    with _WsCase() as c:
        st = {"prog_at": 0.0, "node": "", "qr": None, "err": False, "n": 0}
        blob = b"".join(_frame(type="progress", data={"value": v, "max": 50, "prompt_id": "p"})
                        for v in (1, 2, 3))
        shim._ws_note(blob, st)
        assert shim.STATS["remote_value"] == 3, "一次 recv 里连了好几帧 → 计数取最后一帧"
        assert c.msgs("remote.progress")[-1]["data"]["value"] == 3


def test_ws_side_channel_survives_a_frame_split_and_bad_bytes():
    with _WsCase() as c:
        st = {"prog_at": 0.0, "node": "", "qr": None, "err": False, "n": 0}
        full = _frame(type="executing", data={"node": "KSampler", "prompt_id": "p"})
        shim._ws_note(full[:len(full) // 2], st)     # 被 recv 劈开：这一帧丢掉即可
        shim._ws_note(full[len(full) // 2:], st)
        assert c.msgs("remote.executing") == [], f"劈开的两半都不该产出半条事件：{c.events}"
        for junk in (b"\x81\x02\xfe\xff", b'{"type": "progress"', b"garbage" * 40):
            shim._ws_note(junk, st)                  # 不抛 = 转发路径不受影响
        assert c.events == []


def test_ws_side_channel_labels_who_is_busy_and_who_failed():
    with _WsCase() as c:
        st = {"prog_at": 0.0, "node": "", "qr": None, "err": False, "n": 0, "watch": "p1", "via": "probe"}
        shim._ws_note(_frame(type="executing", data={"node": "KSampler", "prompt_id": "p1"}), st)
        shim._ws_note(_frame(type="executing", data={"node": "KSampler", "prompt_id": "p1"}), st)
        assert len(c.msgs("remote.executing")) == 1, "同一节点不重复发事件"
        assert c.msgs("remote.executing")[0]["data"]["via"] == "probe"
        shim._ws_note(_frame(type="status", data={"status": {"exec_info": {"queue_remaining": 2}},
                                                  "sid": "s"}), st)
        assert shim.STATS["queue_remaining"] == 2
        # 别人 job 的收尾帧先来，不能吃掉我们这条：归属判断必须在去重之前
        shim._ws_note(_frame(type="executing", data={"node": None, "prompt_id": "other"}), st)
        shim._ws_note(_frame(type="executing", data={"node": None, "prompt_id": "p1"}), st)
        assert st["done"] is True, "watched prompt 的 node:null 必须让探针收线"
        shim._ws_note(_frame(type="execution_error", data={"node_id": "7", "node_type": "KSampler",
                                                           "exception_type": "OOM", "prompt_id": "p1"}), st)
        shim._ws_note(_frame(type="execution_error", data={"node_id": "7", "prompt_id": "p1"}), st)
        errs = c.msgs("remote.error")
        assert len(errs) == 1 and errs[0]["lvl"] == "warn", "远端失败只报一次，但必须报"
        assert errs[0]["data"]["exception_type"] == "OOM"


def test_ws_side_channel_stops_emitting_at_the_cap():
    with _WsCase() as c:
        st = {"prog_at": 0.0, "node": "", "qr": None, "err": False, "n": 0}
        for i in range(shim.REMOTE_EV_MAX + 40):
            st["prog_at"] = 0.0                    # 绕过节流，只测上限
            shim._ws_note(_frame(type="progress", data={"value": i, "max": 999, "prompt_id": "p"}), st)
        assert st["n"] == shim.REMOTE_EV_MAX
        assert len(c.msgs()) == shim.REMOTE_EV_MAX, "观测不能把日志写爆"


def _probe_server(handshake_ok: bool = True, frames=()) -> tuple:
    """假 /ws：只应答握手，然后把 frames 原样推下去（测试里不做 WS 分帧，旁路按字节匹配）。"""
    srv = socket.socket()
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("127.0.0.1", 0))
    srv.listen(4)
    log = {"conns": 0, "req": b"", "closed": False}

    def serve():
        while True:
            try:
                cli, _ = srv.accept()
            except OSError:
                return
            log["conns"] = log.get("conns", 0) + 1
            try:
                head = b""
                while b"\r\n\r\n" not in head:
                    piece = cli.recv(4096)
                    if not piece:
                        break
                    head += piece
                log["req"] += head
                cli.sendall(b"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\n"
                            b"Connection: Upgrade\r\n\r\n" if handshake_ok
                            else b"HTTP/1.1 200 OK\r\nContent-Length: 0\r\n\r\n")
                for f in frames:
                    cli.sendall(f)
                cli.settimeout(3.0)
                log["extra"] = cli.recv(1024)       # 探针应当一个字节都不发
            except OSError:
                pass                                # 对端已收线：正是我们要的
            log["closed"] = True
            try:
                cli.close()
            except OSError:
                pass

    t = threading.Thread(target=serve, daemon=True)
    t.start()
    return srv, ("127.0.0.1", srv.getsockname()[1]), log


def _settled(log: dict, until: float = 3.0) -> bool:
    """accept 是另一个线程：探针自己收线后，服务端要把这条连接处理完才记上账。"""
    end = time.time() + until
    while not log.get("closed") and time.time() < end:
        time.sleep(0.02)
    return bool(log.get("closed"))


def test_progress_probe_is_read_only_and_closes_when_the_prompt_ends():
    frames = (_frame(type="status", data={"status": {"exec_info": {"queue_remaining": 0}}}),
              _frame(type="executing", data={"node": "KSampler", "prompt_id": "pA"}),
              _frame(type="progress", data={"value": 7, "max": 20, "prompt_id": "pA"}),
              _frame(type="executing", data={"node": None, "prompt_id": "pA"}))
    srv, up, log = _probe_server(frames=frames)
    with _WsCase() as c:
        try:
            shim._progress_probe(up, "pA")
            assert _settled(log), "服务端没处理完这条连接，下面的断言就没有意义"
        finally:
            srv.close()
        assert log["conns"] == 1
        assert log["extra"] == b"", "探针只读：握手之后不能往远端写一个字节"
        req = log["req"].decode()
        assert "GET /ws?clientId=h3-probe-" in req, req[:80]
        msgs = [e["msg"] for e in c.events]
        assert msgs[0] == "ws.probe_open" and msgs[-1] == "ws.probe_closed", msgs
        # 四帧挤在同一次 recv 里：每类只留最后一帧（要的是「现在在做什么」，不是流水账）
        assert set(msgs[1:-1]) == {"remote.progress", "remote.executing", "remote.status"}, msgs
        assert c.msgs("remote.progress")[-1]["data"] == {"value": 7, "max": 20, "prompt_id": "pA",
                                                         "via": "probe"}
        assert c.msgs("remote.executing")[-1]["data"]["node"] is None
        assert c.msgs("remote.status")[-1]["data"]["queue_remaining"] == 0
        assert (shim.STATS["remote_value"], shim.STATS["queue_remaining"]) == (7, 0), \
            "计数留在 STATS，30 s 心跳顺带带出去（不必再发事件）"
        done = c.events[-1]
        assert done["msg"] == "ws.probe_closed" and done["lvl"] == "info"
        assert done["data"]["why"] == "prompt_done", done
        assert shim._probes == {}, "探针表必须清空，否则并发上限会被自己吃满"


def test_progress_probe_bounds_concurrency_and_reports_a_failed_handshake():
    srv, up, log = _probe_server(handshake_ok=False)
    with _WsCase() as c:
        try:
            shim._progress_probe(up, "pB")
            assert _settled(log)
        finally:
            srv.close()
        assert log["conns"] == 1
        assert [e["msg"] for e in c.events] == ["ws.probe_closed"], "没升级到 101 就没有进度可看"
        assert c.events[0]["lvl"] == "warn" and c.events[0]["data"]["why"].startswith("no_101"), c.events
        assert shim._probes == {}
    with _WsCase() as c2:
        shim._probes["pD"] = True                   # 同一个 prompt 只允许一条探针
        try:
            shim._progress_probe(("127.0.0.1", 1), "pD")
        finally:
            shim._probes.pop("pD", None)
        assert c2.events == []
        for i in range(shim.PROBE_MAX):
            shim._probes[f"filler{i}"] = True
        try:
            shim._progress_probe(("127.0.0.1", 1), "pE")
        finally:
            shim._probes.clear()
        assert [e["msg"] for e in c2.events] == ["ws.probe_skipped"]
        assert c2.events[0]["lvl"] == "warn", "探针漏了要看得见，但同样不能碰转发路径"


def test_prompt_connection_failure_reroutes_once():
    # N6：首选实例 /prompt 直接掐断连接（远端没建成作业）→ 换下一台重投，主进程看到成功。
    def body(c, ups):
        # 先打一次 /queue 让选路稳定（首轮 system_stats 探测本身也会吃掉一次连接失败），
        # 本用例断言的是「提交时的改道」，不是预热阶段的抖动。
        c.get("/queue")
        ups[2].reject_prompt = True          # vram_free 会先选 C
        _RAISE_TARGETS["ups"] = [u for u in ups if u.reject_prompt]
        status, pid = c.submit("cli-reroute")
        assert status == 200 and pid, (status, pid)
        hits = [u.hits.get("/prompt", 0) for u in ups]
        assert sum(hits) == 2 and max(hits) == 1, f"改道一次、不重复投: {hits}"
        routed = [e for e in c.events if e["msg"] == "prompt.rerouted"]
        assert len(routed) == 1 and routed[0]["lvl"] == "warn", routed
        errs = [e for e in c.events if e["msg"] == "upstream.error"]
        assert all(e["data"]["path"] == "/prompt" for e in errs), errs
        assert shim.STATS["upstream_errors"] >= 1

    def body_all_down(c, ups):
        for u in ups:
            u.reject_prompt = True
        _RAISE_TARGETS["ups"] = list(ups)
        # 三台全挂 → shim 收敛成 502。生产 http.client 读不到应答就是 RemoteDisconnected，
        # 假上游的 close 会被 BaseHTTPRequestHandler 吞成别的异常，所以这里也 mock 掉。
        st, data = c._io("POST", "/prompt", json.dumps(graph("cli-down")).encode(), timeout=40)
        assert st == 502, (st, data[:80])
        assert not any(e["msg"] == "prompt.rerouted" for e in c.events), \
            "全部失败时不该有改道成功的事件"
        errs = [e for e in c.events if e["msg"] == "upstream.error"]
        assert len([e for e in errs if e["data"]["path"] == "/prompt"]) == 3, errs

    with_case(body, capture_events=True, roundtrip=_raise_roundtrip)
    with_case(body_all_down, capture_events=True, roundtrip=_raise_roundtrip)


def test_prompt_never_reroutes_after_a_response():
    # 远端只要回过响应就可能已入队（如校验前已建 prompt），重投 = 重复出片 → 一律原样回传。
    def body_400(c, ups):
        # 图里引用未上传的素材 → 假上游业务拒绝 400（已应答，绝不重投）
        status, data = c._io("POST", "/prompt",
                             json.dumps(graph("cli-400", image="ghost.png")).encode())
        assert status == 400, (status, data[:80])
        hits = [u.hits.get("/prompt", 0) for u in ups]
        assert sum(hits) == 1 and max(hits) == 1, f"400 不得跨实例重试: {hits}"
        assert not any(e["msg"] in ("prompt.rerouted", "upstream.error") for e in c.events)

    def body_garbage(c, ups):
        ups[2].prompt_body = b"<html>502 bad gateway</html>"   # 非 JSON 也算「已应答」
        status, data = c._io("POST", "/prompt", json.dumps(graph("cli-garbage")).encode())
        assert status == 200 and data == ups[2].prompt_body, (status, data[:60])
        hits = [u.hits.get("/prompt", 0) for u in ups]
        assert sum(hits) == 1, f"不可解析响应同样不得重投: {hits}"

    with_case(body_400, capture_events=True)
    with_case(body_garbage, capture_events=True)


def test_ws_tunnel_forwards_coalesced_101_rest_to_client():
    """上游 101 响应头与首批 WS 帧合在一个包里时，rest 必须转给客户端，不许回灌上游。"""
    first = b"\x81\x05hello"
    received, upstream_extra, got = [], [], []

    srv = socket.socket()
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    port = srv.getsockname()[1]

    def upstream_side():
        cli, _ = srv.accept()
        received.append(cli.recv(4096))
        cli.sendall(b"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\n"
                    b"Connection: Upgrade\r\n\r\n" + first)
        cli.settimeout(1.5)
        try:
            upstream_extra.append(cli.recv(1024))
        except OSError:
            upstream_extra.append(b"")
        cli.close()
        srv.close()

    t = threading.Thread(target=upstream_side, daemon=True)
    t.start()
    client, peer = socket.socketpair()
    fake = types.SimpleNamespace(
        command="GET", path="/ws?clientId=wsrest",
        headers={"Upgrade": "websocket", "Connection": "Upgrade", "Host": "127.0.0.1:8188"},
        connection=peer, rfile=peer.makefile("rb"), wfile=peer.makefile("wb"),
        errors=[], send_error=lambda code: fake.errors.append(code))

    def reader():
        client.settimeout(3.0)
        try:
            got.append(client.recv(4096))
        except OSError:
            pass
        finally:
            # 让 _ws_tunnel 的 client->up pump 收到 EOF 收线，否则 t1.join() 永远等
            client.close()

    rd = threading.Thread(target=reader, daemon=True)
    rd.start()
    old = (shim.find_client, shim.bind_client)
    shim.find_client = lambda cid: ("127.0.0.1", port)
    shim.bind_client = lambda cid, u: None
    try:
        with _WsCase() as c:
            shim.Handler._ws_tunnel(fake)
            assert fake.errors == [], fake.errors
            assert b"Host: 127.0.0.1:%d" % port in received[0], received[0]
            assert any(e["msg"] == "ws.routed" for e in c.events)
    finally:
        shim.find_client, shim.bind_client = old
        client.close(); peer.close()
        t.join(3.0); rd.join(3.0)
    assert upstream_extra == [b""], f"首批帧被回灌上游了：{upstream_extra}"
    assert first in b"".join(got), f"合并在 101 里的首批帧没送到客户端：{got}"


def test_ws_tunnel_connect_failure_emits_502_without_stderr():
    """上游不可达时不许把 OSError 漏到 stderr（主进程白名单外日志），要出事件 + 502。"""
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    dead = srv.getsockname()[1]
    srv.close()
    client, peer = socket.socketpair()
    fake = types.SimpleNamespace(
        command="GET", path="/ws?clientId=wsdead",
        headers={"Upgrade": "websocket", "Connection": "Upgrade", "Host": "127.0.0.1:8188"},
        connection=peer, rfile=peer.makefile("rb"), wfile=peer.makefile("wb"),
        errors=[], send_error=lambda code: fake.errors.append(code))
    old = (shim.find_client, shim.bind_client)
    shim.find_client = lambda cid: ("127.0.0.1", dead)
    shim.bind_client = lambda cid, u: None
    try:
        with _WsCase() as c:
            shim.Handler._ws_tunnel(fake)
            assert fake.errors == [502], fake.errors
            fail = [e for e in c.events if e["msg"] == "ws.connect_failed"]
            assert len(fail) == 1 and fail[0]["lvl"] == "warn", c.events
            assert fail[0]["data"]["upstream"] == f"127.0.0.1:{dead}", fail
    finally:
        shim.find_client, shim.bind_client = old
        client.close(); peer.close()


if __name__ == "__main__":
    fns = [(k, v) for k, v in sorted(globals().items()) if k.startswith("test_")]
    for name, fn in fns:
        fn()
        print(f"✅ {name}")
    print(f"\n{len(fns)} 项通过（多实例选路与实例亲和）")
