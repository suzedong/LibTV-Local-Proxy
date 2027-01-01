"""MiniMax Design L1：安装态、亲和与 HTTP/WS 透传的本地回归。

不依赖远端 4090，也不读写 ~/.hub。直接运行：python3 tests/test_design_proxy.py
"""
from __future__ import annotations

import http.client
import json
import os
import re
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import types
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

os.environ.setdefault("H3_LOG_DIR", os.path.join(tempfile.gettempdir(), "h3_test_logs"))
os.environ["HUB_PLUGIN_DATA_DIR"] = tempfile.mkdtemp(prefix="h3_design_test_data_")
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "runtime"))
import design_proxy as d  # noqa: E402

TARGET = "darwin-arm64"
VERSION = "0.1.15"
BUILD = "build-test-1"
TEST_I2V_ID = d.h3_template_id("minimax_h3_bf16_i2v")
TEST_I2V = d.H3_VARIANTS[TEST_I2V_ID]


def make_plugin(root: str) -> str:
    plugin = os.path.join(root, "plugin")
    os.makedirs(os.path.join(plugin, "hub"))
    with open(os.path.join(plugin, "hub", "backend-bundle.json"), "w", encoding="utf-8") as fh:
        json.dump({"targets": {TARGET: {"bundle": {
            "version": VERSION, "buildId": BUILD, "launchArgs": ["--enable-manager"],
        }}}}, fh)
    return plugin


def prepare(root: str):
    data = os.path.join(root, "data")
    install = os.path.join(root, "install")
    plugin = make_plugin(root)
    info = d.prepare_state(data, install, plugin, TARGET)
    return data, install, plugin, info


def test_prepare_matches_bundle_and_is_idempotent():
    with tempfile.TemporaryDirectory() as root:
        data, install, plugin, info = prepare(root)
        current = d.read_json(info["currentPath"])
        assert current["version"] == VERSION
        assert current["target"] == TARGET
        assert current["buildId"] == BUILD
        assert current["directory"] == info["directory"]
        assert os.path.isfile(info["readyPath"])
        assert os.path.isdir(os.path.join(info["userdata"], "models"))

        again = d.prepare_state(data, install, plugin, TARGET)
        assert again["created"] is False
        assert d.read_json(info["currentPath"]) == current


def test_prepare_refuses_version_drift_and_real_partial_install():
    with tempfile.TemporaryDirectory() as root:
        data, install, plugin, info = prepare(root)
        current_path = info["currentPath"]
        current = d.read_json(current_path)
        current["buildId"] = "other"
        d.atomic_json(current_path, current)
        try:
            d.prepare_state(data, install, plugin, TARGET)
        except d.DesignError:
            pass
        else:
            raise AssertionError("版本漂移必须拒绝覆盖")

    with tempfile.TemporaryDirectory() as root:
        data, install, plugin, info = prepare(root)
        os.unlink(info["readyPath"])
        current = d.read_json(info["currentPath"])
        current.pop("managedBy")
        d.atomic_json(info["currentPath"], current)
        try:
            d.prepare_state(data, install, plugin, TARGET)
        except d.DesignError:
            pass
        else:
            raise AssertionError("真实安装缺 .ready 时不能伪造 alreadyInstalled")


def test_purge_only_removes_files_created_by_proxy():
    with tempfile.TemporaryDirectory() as root:
        data, install, plugin, info = prepare(root)
        result = d.purge_prepared_state(data, install)
        assert info["currentPath"] in result["removed"]
        assert info["readyPath"] in result["removed"]
        assert os.path.isdir(info["userdata"])
        assert os.path.isdir(os.path.join(info["userdata"], "models"))
        assert d.purge_prepared_state(data, install)["current"] == "missing-or-invalid"


def test_rewrite_system_stats_only_changes_argv():
    raw = {"system": {"argv": ["main.py", "--port", "8000", "--base-directory", "/remote"]},
           "devices": [{"type": "cuda", "vram_free": 123}]}
    out = json.loads(d.rewrite_system_stats(json.dumps(raw).encode(), "/tmp/userdata", 18188))
    assert out["system"]["argv"][-1] == "/tmp/userdata"
    assert out["system"]["argv"][out["system"]["argv"].index("--port") + 1] == "18188"
    assert out["devices"] == raw["devices"]
    assert out["system"]["argv"][0] == "main.py"


def test_rewrite_system_stats_maps_the_other_profile_host_to_current():
    # Design 内置 agent 读 argv 自报地址；档案切 wan 后 LAN 口必须换成公网口，反之亦然。
    raw = {"system": {"argv": ["main.py", "--listen", "10.203.3.52",
                               "--extra", "http://10.203.3.52:8188/x"]}}
    body = json.dumps(raw).encode()
    wan = json.loads(d.rewrite_system_stats(body, "/tmp/u", 18188,
                                            [("121.17.49.99", 8000)]))["system"]["argv"]
    assert wan[:5] == ["main.py", "--listen", "121.17.49.99",
                       "--extra", "http://121.17.49.99:8188/x"]
    lan = json.loads(d.rewrite_system_stats(body, "/tmp/u", 18188,
                                            [("10.203.3.52", 8000)]))["system"]["argv"][:5]
    assert lan == raw["system"]["argv"]          # 对称：lan 档案下原样不动
    # 第三方 upstream（非档案口）时不拿档案去换，argv 保持远端自报。
    other = json.loads(d.rewrite_system_stats(
        body, "/tmp/u", 18188, [("203.0.113.9", 8000)]))["system"]["argv"][:5]
    assert other == raw["system"]["argv"]


def test_system_stats_cache_serves_one_background_refresh():
    cache = d.SystemStatsCache([("127.0.0.1", 8000)], "/tmp/userdata", 18188)
    body = b'{"system":{"argv":["main.py"]}}'
    assert cache.snapshot() is None
    cache.store(body, "127.0.0.1:8000")
    assert cache.snapshot()[2:] == ("fresh", False)
    cache.fetched_at -= d.STATS_TTL_SECONDS + 1
    cache.last_attempt -= d.STATS_TTL_SECONDS + 1
    snap = cache.snapshot()
    assert snap[:3] == (body, "127.0.0.1:8000", "stale")
    assert snap[3] is True
    assert cache.snapshot()[3] is False
    cache.store(body, "127.0.0.1:8000")
    assert cache.snapshot()[2:] == ("fresh", False)


def test_system_stats_cache_restores_last_success_after_restart():
    with tempfile.TemporaryDirectory(prefix="h3-design-stats-state-") as state_dir:
        first = d.SystemStatsCache([("127.0.0.1", 8000)], "/tmp/userdata", 18188, state_dir)
        body = b'{"system":{"argv":["main.py"]}}'
        first.store(body, "127.0.0.1:8000")
        restored = d.SystemStatsCache(
            [("127.0.0.1", 8000)], "/tmp/userdata", 18188, state_dir)
        snap = restored.snapshot()
        assert snap[:3] == (body, "127.0.0.1:8000", "stale")
        assert snap[3] is True


def test_system_stats_cache_ignores_corrupt_persisted_fields():
    with tempfile.TemporaryDirectory(prefix="h3-design-stats-corrupt-") as state_dir:
        cache_path = os.path.join(state_dir, "system-stats-cache.json")
        cases = (
            {"version": 1, "body": 123, "upstream": "a:8000"},
            {"version": 1, "body": None, "upstream": "a:8000"},
            {"version": 1, "body": "{}", "upstream": None},
            {"version": 2, "body": "{}", "upstream": "a:8000"},
        )
        for saved in cases:
            d.atomic_json(cache_path, saved)
            restored = d.SystemStatsCache(
                [("127.0.0.1", 8000)], "/tmp/userdata", 18188, state_dir)
            assert restored.body is None, saved


def test_system_stats_cold_failure_is_shared_by_concurrent_waiters():
    cache = d.SystemStatsCache([("127.0.0.1", 8000)], "/tmp/userdata")
    calls = []
    calls_lock = threading.Lock()
    fetch_started = threading.Event()
    release_fetch = threading.Event()

    def fake_fetch():
        with calls_lock:
            calls.append(1)
        fetch_started.set()
        release_fetch.wait(2)
        return None

    cache.fetch = fake_fetch
    results = []
    threads = [threading.Thread(target=lambda: results.append(cache.ensure()))
               for _ in range(8)]
    for thread in threads:
        thread.start()
    assert fetch_started.wait(1)
    release_fetch.set()
    for thread in threads:
        thread.join(timeout=3)
        assert not thread.is_alive()
    assert len(calls) == 1, f"冷启动失败应只抓一轮，实得 {len(calls)}"
    assert results == [None] * 8
    assert cache.ensure() is None and len(calls) == 1, "失败退避期内不应立刻重试"


def test_system_stats_broken_pipe_still_schedules_refresh():
    cache = d.SystemStatsCache([("127.0.0.1", 8000)], "/tmp/userdata")
    cache.store(b'{"system":{"argv":[]}}', "cached:18188")
    cache.fetched_at -= d.STATS_TTL_SECONDS + 1
    cache.last_attempt -= d.STATS_TTL_SECONDS + 1
    assert cache.refreshing is False
    refreshed = threading.Event()

    def fake_refresh():
        cache.refresh_failed()
        refreshed.set()

    cache.refresh = fake_refresh

    class BrokenOutput:
        def write(self, body):
            raise BrokenPipeError("client gone")

    handler = types.SimpleNamespace(
        server=types.SimpleNamespace(stats_cache=cache), wfile=BrokenOutput(),
        send_response=lambda status: None, send_header=lambda key, value: None,
        end_headers=lambda: None, _cors=lambda: None)
    try:
        d.Handler._handle_system_stats(handler, "/system_stats")
    except BrokenPipeError:
        pass
    else:
        raise AssertionError("写响应失败应继续向上抛出")
    assert refreshed.wait(2), "响应写失败后仍必须执行刷新"
    assert cache.refreshing is False


def test_system_stats_cold_fetch_uses_first_successful_upstream():
    cache = d.SystemStatsCache([("slow", 8000), ("fast", 8001)], "/tmp/userdata")
    release = threading.Event()

    def fake_fetch_one(idx):
        if idx == 0:
            release.wait(2)
            return b"slow", "slow:8000"
        return b"fast", "fast:8001"

    cache._fetch_one = fake_fetch_one
    try:
        assert cache.fetch() == (b"fast", "fast:8001")
    finally:
        release.set()


def test_system_stats_http_serves_last_success_without_upstream():
    userdata = tempfile.mkdtemp(prefix="h3-design-stats-")
    router = d.Router([("127.0.0.1", 1)])
    server = d.DesignHTTPServer(("127.0.0.1", 0), router, userdata)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        body = b'{"system":{"argv":["main.py","--base-directory","/tmp/userdata"]}}'
        server.stats_cache.store(body, "cached:18188")
        server.stats_cache.fetched_at -= d.STATS_TTL_SECONDS + 1
        conn = http.client.HTTPConnection("127.0.0.1", server.server_address[1], timeout=2)
        conn.request("GET", "/system_stats")
        resp = conn.getresponse()
        assert resp.status == 200
        assert resp.read() == body
        conn.close()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)


def test_router_affinity_for_client_prompt_and_files():
    router = d.Router([("a", 8000), ("b", 8001)])
    assert router.choose_ws("client-a") == 0
    body = {"client_id": "client-a", "prompt": {"1": {"inputs": {}}}}
    assert router.choose("POST", "/prompt", {}, body) == 0

    assert router.choose_ws("client-b") == 1
    body_b = {"client_id": "client-b", "prompt": {"1": {"inputs": {}}}}
    assert router.choose("POST", "/prompt", {}, body_b) == 1
    router.remember("POST", "/prompt", {}, body_b, 200, b'{"prompt_id":"p-b"}')
    assert router.choose("GET", "/history/p-b", {}) == 1

    router._remember_file("output", "", "b.png", 1)
    query = {"filename": ["b.png"], "subfolder": [""], "type": ["output"]}
    assert router.choose("GET", "/view", query) == 1


def test_router_persists_and_restores_running_task_affinity():
    with tempfile.TemporaryDirectory(prefix="h3-design-routes-") as state_dir:
        upstreams = [("a", 8000), ("b", 8001)]
        first = d.Router(upstreams, state_dir)
        assert first.choose_ws("c-a") == 0
        assert first.choose_ws("c-b") == 1
        body = {"client_id": "c-b", "prompt": {"1": {"inputs": {}}}}
        assert first.choose("POST", "/prompt", {}, body) == 1
        first.remember("POST", "/prompt", {}, body, 200, b'{"prompt_id":"p1"}')
        history = json.dumps({"p1": {"outputs": {"9": {"images": [
            {"filename": "out-b.png", "subfolder": "", "type": "output"}]}}}}).encode()
        query = {"client_id": ["c-b"]}
        first.remember("GET", "/history/p1", query, None, 200, history)
        view_query = {"filename": ["out-b.png"], "subfolder": [""], "type": ["output"]}
        assert first.view_prompt_id("/view", view_query) == "p1"
        assert first.view_prompt_id(
            "/view", {"filename": ["out-b.png"], "type": ["output"]}) == "p1"
        assert first.view_prompt_id("/view", {"filename": ["missing.png"]}) == ""
        assert first.view_prompt_id("/history/p1", view_query) == ""

        history2 = json.dumps({"p2": {"outputs": {"9": {"images": [
            {"filename": "out-b.png", "subfolder": "other", "type": "output"}]}}}}).encode()
        first.remember("GET", "/history/p2", query, None, 200, history2)
        assert first.view_prompt_id("/view", view_query) == "p1"
        assert first.view_prompt_id(
            "/view", {"filename": ["out-b.png"], "type": ["output"]}) == ""

        history3 = json.dumps({"p3": {"outputs": {"9": {"images": [
            {"filename": "out-b.png", "subfolder": "", "type": "output"}]}}}}).encode()
        first.remember("GET", "/history/p3", query, None, 200, history3)
        assert first.view_prompt_id("/view", view_query) == "", "同名产物属于多个 prompt 时不得猜"

        route_path = os.path.join(state_dir, "router-routes.json")
        assert os.path.isfile(route_path)
        assert os.stat(route_path).st_mode & 0o777 == 0o600

        restored = d.Router(upstreams, state_dir)
        assert restored.clients == {"c-a": 0, "c-b": 1}
        assert restored.prompts["p1"] == 1
        assert restored.choose("GET", "/history/p1", query) == 1
        assert restored.choose("GET", "/view", view_query) == 1
        assert restored.view_prompt_id("/view", view_query) == ""
        assert restored.choose("POST", "/prompt", {}, body) == 1

        changed = d.Router([("a", 8000), ("b", 9001)], state_dir)
        assert changed.clients == {} and changed.prompts == {} and changed.files == {}

        with open(route_path, "w", encoding="utf-8") as fh:
            fh.write("[]")
        invalid = d.Router(upstreams, state_dir)
        assert invalid.clients == {} and invalid.prompts == {} and invalid.files == {}


class TruncatedViewUpstream(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        pass

    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Type", "image/png")
        self.send_header("Content-Length", "100")
        self.end_headers()
        self.wfile.write(b"only-eleven")
        self.wfile.flush()
        self.close_connection = True

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        self.rfile.read(length)
        body = b'{"prompt_id":"p-ok"}'
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class Upstream(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        pass

    def _send(self, status: int, body: bytes, content_type="application/json", extra=None):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        for key, value in (extra or {}).items():
            self.send_header(key, value)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def do_GET(self):
        path = self.path.split("?", 1)[0]
        if path == "/api" or path.startswith("/api/"):
            path = "/" if path == "/api" else path[4:]
        if (self.headers.get("Upgrade") or "").lower() == "websocket":
            if self.headers.get("Sec-Fetch-Site") == "cross-site":
                self._send(403, b"")
                return
            self.close_connection = True
            self.send_response(101)
            self.send_header("Upgrade", "websocket")
            self.send_header("Connection", "Upgrade")
            self.end_headers()
            self.wfile.flush()
            while True:
                block = self.connection.recv(65536)
                if not block:
                    break
                self.connection.sendall(b"echo:" + block)
            return
        if path == "/system_stats":
            if self.headers.get("Sec-Fetch-Site") == "cross-site":
                self._send(403, b"")
                return
            body = json.dumps({"system": {"argv": ["main.py", "--base-directory", "/remote"]},
                               "devices": [{"type": "cuda", "vram_free": 9}]}).encode()
            self._send(200, body)
        elif path == "/history/p1":
            body = json.dumps({"p1": {"outputs": {"9": {"images": [
                {"filename": "out.png", "subfolder": "", "type": "output"}]}}}}).encode()
            self._send(200, body)
        elif path == "/view":
            self._send(200, b"PNG-DATA", "image/png")
        else:
            self._send(404, b'{"error":"not found"}')

    def do_POST(self):
        path = self.path.split("?", 1)[0]
        if path.startswith("/api/"):
            path = path[4:]
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length)
        if path == "/prompt":
            body = json.dumps({"prompt_id": "p1", "number": 1, "node_errors": {}}).encode()
            self._send(200, body)
        elif path == "/upload/image":
            assert raw
            self._send(200, b'{"name":"in.png","subfolder":"","type":"input"}')
        else:
            self._send(404, b"{}")


def request(port: int, method: str, path: str, body=None, headers=None):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    conn.request(method, path, body=body, headers=headers or {})
    response = conn.getresponse()
    data = response.read()
    result = response.status, dict(response.getheaders()), data
    conn.close()
    return result


def test_queue_fanout_merges_running_and_pending_from_every_instance():
    class QueueUpstream(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            pass

        def do_GET(self):
            if self.path.split("?", 1)[0] not in ("/queue", "/api/queue"):
                self.send_error(404)
                return
            prompt_id = self.server.prompt_id
            body = json.dumps({
                "queue_running": [[1, prompt_id + "-running"]],
                "queue_pending": [[2, prompt_id + "-pending"]],
            }).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    servers = []
    proxy = None
    try:
        for pid in ("q0", "q1", "q2"):
            upstream = ThreadingHTTPServer(("127.0.0.1", 0), QueueUpstream)
            upstream.prompt_id = pid
            servers.append(upstream)
            threading.Thread(target=upstream.serve_forever, daemon=True).start()
        router = d.Router([("127.0.0.1", s.server_address[1]) for s in servers])
        proxy = d.DesignHTTPServer(("127.0.0.1", 0), router, "/tmp/managed-userdata")
        threading.Thread(target=proxy.serve_forever, daemon=True).start()

        status, _, raw = request(proxy.server_address[1], "GET", "/api/queue?clientId=c1")
        assert status == 200, (status, raw[:500])
        queue = json.loads(raw)
        running = [row[1] for row in queue["queue_running"]]
        pending = [row[1] for row in queue["queue_pending"]]
        assert running == ["q0-running", "q1-running", "q2-running"], running
        assert pending == ["q0-pending", "q1-pending", "q2-pending"], pending

        # 0.5 s 内的并发/连续轮询复用同一聚合体，不改变 gateway 看到的数组结构。
        status, _, raw2 = request(proxy.server_address[1], "GET", "/api/queue?clientId=c1")
        assert status == 200 and json.loads(raw2) == queue
    finally:
        if proxy is not None:
            proxy.shutdown()
            proxy.server_close()
        for upstream in servers:
            upstream.shutdown()
            upstream.server_close()


def run_queue_prompt_race(inflight: bool):
    class QueueRaceUpstream(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            pass

        def do_GET(self):
            if self.path.split("?", 1)[0] not in ("/queue", "/api/queue"):
                self.send_error(404)
                return
            with self.server.state_lock:
                self.server.queue_seen += 1
                block = (inflight and self.server.idx == 0
                         and self.server.queue_seen == 1)
                prompt_id = self.server.accepted_pid
            body = json.dumps({
                "queue_running": [[1, prompt_id]] if prompt_id else [],
                "queue_pending": [],
            }).encode()
            if block:
                self.server.read_started.set()
                self.server.release_read.wait(5)
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self):
            if self.path.split("?", 1)[0] != "/prompt":
                self.send_error(404)
                return
            length = int(self.headers.get("Content-Length", "0"))
            self.rfile.read(length)
            with self.server.state_lock:
                self.server.accepted_pid = "p-new"
            body = b'{"prompt_id":"p-new","number":1,"node_errors":{}}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    old_ttl = d.QUEUE_CACHE_TTL
    d.QUEUE_CACHE_TTL = 30
    servers = []
    proxy = None
    old_query = None
    try:
        for idx in range(2):
            upstream = ThreadingHTTPServer(("127.0.0.1", 0), QueueRaceUpstream)
            upstream.idx = idx
            upstream.queue_seen = 0
            upstream.accepted_pid = None
            upstream.state_lock = threading.Lock()
            upstream.read_started = threading.Event()
            upstream.release_read = threading.Event()
            servers.append(upstream)
            threading.Thread(target=upstream.serve_forever, daemon=True).start()
        proxy = d.DesignHTTPServer(
            ("127.0.0.1", 0),
            d.Router([("127.0.0.1", s.server_address[1]) for s in servers]),
            "/tmp/managed-userdata")
        threading.Thread(target=proxy.serve_forever, daemon=True).start()
        port = proxy.server_address[1]
        path = "/api/queue?clientId=race"

        if not inflight:
            status, _, raw = request(port, "GET", path)
            assert status == 200 and b"p-new" not in raw, (status, raw[:500])

        if inflight:
            # 让第一轮 fan-out 留在上游；POST 必须能在旧读取尚未结束时完成。
            old_query = threading.Thread(target=request, args=(port, "GET", path), daemon=True)
            old_query.start()
            assert servers[0].read_started.wait(5), "旧 queue 读取没有进入阻塞点"

        status, _, raw = request(
            port, "POST", "/prompt",
            body=json.dumps({"client_id": "race", "prompt": {"1": {"class_type": "X"}}}).encode(),
            headers={"Content-Type": "application/json"})
        assert status == 200, (status, raw[:500])

        if inflight:
            servers[0].release_read.set()
            old_query.join(5)
            assert not old_query.is_alive(), "旧 queue 读取没有结束"

        status, _, raw = request(port, "GET", path)
        queue = json.loads(raw)
        running = [row[1] for row in queue.get("queue_running", [])]
        assert status == 200 and "p-new" in running, (
            "inflight" if inflight else "cached", status, running)
        assert [s.queue_seen for s in servers] == [2, 2], [s.queue_seen for s in servers]
    finally:
        for upstream in servers:
            upstream.release_read.set()
        if old_query is not None:
            old_query.join(5)
        if proxy is not None:
            proxy.shutdown()
            proxy.server_close()
        for upstream in servers:
            upstream.shutdown()
            upstream.server_close()
        d.QUEUE_CACHE_TTL = old_ttl


def test_queue_cached_snapshot_is_invalidated_by_successful_prompt():
    run_queue_prompt_race(False)


def test_queue_inflight_snapshot_cannot_refill_cache_after_prompt():
    run_queue_prompt_race(True)


def test_queue_fanout_returns_502_when_any_instance_fails():
    class QueueUpstream(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            pass

        def do_GET(self):
            if self.path.split("?", 1)[0] not in ("/queue", "/api/queue"):
                self.send_error(404)
                return
            self.server.queue_seen += 1
            if self.server.queue_status != 200:
                self.send_error(self.server.queue_status)
                return
            prompt_id = self.server.prompt_id
            body = json.dumps({
                "queue_running": [[1, prompt_id + "-running"]],
                "queue_pending": [[2, prompt_id + "-pending"]],
            }).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    for failure in ("http500", "unreachable"):
        servers = []
        proxy = None
        try:
            upstreams = []
            for idx in range(3):
                if failure == "unreachable" and idx == 2:
                    # 关闭预留端口：连接会立即被拒绝，模拟其中一台不可达。
                    reserved = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                    reserved.bind(("127.0.0.1", 0))
                    unreachable = reserved.getsockname()
                    reserved.close()
                    upstreams.append(unreachable)
                    continue
                upstream = ThreadingHTTPServer(("127.0.0.1", 0), QueueUpstream)
                upstream.prompt_id = f"{failure}-q{idx}"
                upstream.queue_status = 500 if failure == "http500" and idx == 2 else 200
                upstream.queue_seen = 0
                servers.append(upstream)
                upstreams.append(upstream.server_address)
                threading.Thread(target=upstream.serve_forever, daemon=True).start()

            router = d.Router(upstreams)
            proxy = d.DesignHTTPServer(("127.0.0.1", 0), router, "/tmp/managed-userdata")
            threading.Thread(target=proxy.serve_forever, daemon=True).start()

            status, _, raw = request(proxy.server_address[1], "GET", "/api/queue?clientId=c1")
            assert status == 502, (failure, status, raw[:500])
            assert b"-running" not in raw and b"-pending" not in raw, (failure, raw[:500])
            healthy = [s for s in servers if s.queue_status == 200]
            assert len(healthy) == 2
            assert all(s.queue_seen == 1 for s in healthy), (
                failure, [(s.prompt_id, s.queue_seen) for s in servers])
        finally:
            if proxy is not None:
                proxy.shutdown()
                proxy.server_close()
            for upstream in servers:
                upstream.shutdown()
                upstream.server_close()


def test_http_and_websocket_roundtrip():
    upstream = ThreadingHTTPServer(("127.0.0.1", 0), Upstream)
    upstream_port = upstream.server_address[1]
    ut = threading.Thread(target=upstream.serve_forever, daemon=True)
    ut.start()
    proxy = d.DesignHTTPServer(("127.0.0.1", 0), d.Router([("127.0.0.1", upstream_port)]),
                               "/tmp/managed-userdata")
    proxy_port = proxy.server_address[1]
    pt = threading.Thread(target=proxy.serve_forever, daemon=True)
    pt.start()
    try:
        status, headers, _ = request(proxy_port, "OPTIONS", "/prompt", headers={
            "Origin": "https://design.example",
            "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Private-Network": "true",
        })
        assert status == 204
        assert headers["Access-Control-Allow-Origin"] == "https://design.example"
        assert headers["Access-Control-Allow-Private-Network"] == "true"

        for stats_path in ("/system_stats", "/api/system_stats"):
            headers = ({"Origin": "http://design.localhost:8003",
                        "Sec-Fetch-Site": "cross-site"} if stats_path.startswith("/api/") else None)
            status, _, raw = request(proxy_port, "GET", stats_path, headers=headers)
            assert status == 200, (stats_path, status, raw[:500])
            stats = json.loads(raw)
            argv = stats["system"]["argv"]
            assert argv[argv.index("--base-directory") + 1] == "/tmp/managed-userdata"
            assert stats["devices"] == [{"type": "cuda", "vram_free": 9}]

        prompt = json.dumps({"client_id": "c1", "prompt": {"1": {"inputs": {}}}}).encode()
        status, _, raw = request(proxy_port, "POST", "/api/prompt", prompt,
                                 {"Content-Type": "application/json"})
        assert status == 200 and json.loads(raw)["prompt_id"] == "p1"
        assert proxy.router.prompts["p1"] == 0
        status, _, _ = request(proxy_port, "GET", "/api/history/p1")
        assert status == 200
        assert ("output", "", "out.png") in proxy.router.files
        before_view_events = len(_design_events())
        status, _, raw = request(proxy_port, "GET", "/api/view?filename=out.png&type=output")
        assert status == 200 and raw == b"PNG-DATA"
        view_event = None
        deadline = time.time() + 2
        while time.time() < deadline and view_event is None:
            view_event = next((e for e in _design_events()[before_view_events:]
                               if e.get("msg") == "http.request"
                               and e.get("data", {}).get("path") == "/api/view"), None)
            if view_event is None:
                time.sleep(0.02)
        assert view_event is not None and view_event["data"]["prompt_id"] == "p1", view_event
        status, _, raw = request(proxy_port, "POST", "/api/upload/image", b"multipart-body",
                                 {"Content-Type": "multipart/form-data; boundary=x"})
        assert status == 200 and json.loads(raw)["name"] == "in.png"

        client = socket.create_connection(("127.0.0.1", proxy_port), timeout=5)
        client.settimeout(5)
        handshake = (
            "GET /ws?clientId=c1 HTTP/1.1\r\nHost: 127.0.0.1\r\nUpgrade: websocket\r\n"
            "Connection: Upgrade\r\nSec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\n"
            "Sec-WebSocket-Version: 13\r\nSec-Fetch-Site: cross-site\r\n\r\n"
        )
        client.sendall(handshake.encode())
        response = b""
        while b"\r\n\r\n" not in response:
            response += client.recv(4096)
        assert response.startswith(b"HTTP/1.1 101"), response[:200]
        client.sendall(b"hello")
        echo = client.recv(1024)
        assert echo == b"echo:hello", echo
        client.close()
    finally:
        proxy.shutdown()
        proxy.server_close()
        upstream.shutdown()
        upstream.server_close()


def test_truncated_view_closes_promptly_and_proxy_survives():
    upstream = ThreadingHTTPServer(("127.0.0.1", 0), TruncatedViewUpstream)
    upstream.daemon_threads = True
    upstream_port = upstream.server_address[1]
    ut = threading.Thread(target=upstream.serve_forever, daemon=True)
    ut.start()
    proxy = d.DesignHTTPServer(
        ("127.0.0.1", 0), d.Router([("127.0.0.1", upstream_port)]), "/tmp/userdata")
    proxy_port = proxy.server_address[1]
    pt = threading.Thread(target=proxy.serve_forever, daemon=True)
    pt.start()
    try:
        conn = http.client.HTTPConnection("127.0.0.1", proxy_port, timeout=2)
        conn.request("GET", "/view?filename=out.png&type=output")
        response = conn.getresponse()
        assert response.status == 200
        try:
            response.read()
        except http.client.IncompleteRead:
            pass
        else:
            raise AssertionError("截断的 /view 必须让客户端立即发现不完整，不能继续等待 Content-Length")
        finally:
            conn.close()

        status, _, raw = request(proxy_port, "POST", "/prompt", b'{"client_id":"c1"}',
                                 {"Content-Type": "application/json"})
        assert status == 200 and json.loads(raw)["prompt_id"] == "p-ok"
    finally:
        proxy.shutdown()
        proxy.server_close()
        upstream.shutdown()
        upstream.server_close()
        pt.join(timeout=3)
        ut.join(timeout=3)


class BigViewUpstream(BaseHTTPRequestHandler):
    """大响应 + 客户端半路消失：真实事故里内嵌前端就是这么断的。

    慢慢灌（20 ms 一块）：内核收发缓存能吞掉好几 MiB，一次性写完会让反代在 RST 到达
    之前就「成功」收工，测不到取消那条路径。
    """
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        pass

    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Type", "image/png")
        self.send_header("Content-Length", str(200 * 65536))
        self.end_headers()
        try:
            for _ in range(200):
                self.wfile.write(b"\0" * 65536)
                self.wfile.flush()
                time.sleep(0.02)
        except OSError:
            self.close_connection = True


def _design_events():
    out = []
    try:
        with open(d.LOG_PATH, encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if line:
                    try:
                        out.append(json.loads(line))
                    except ValueError:
                        pass
    except OSError:
        pass
    return out


def test_client_abort_on_view_is_not_an_upstream_error():
    """客户端取消预览下载 ≠ 上游故障：不能记 upstream.error（那会把成功的生成染成 ERR）。"""
    upstream = ThreadingHTTPServer(("127.0.0.1", 0), BigViewUpstream)
    upstream.daemon_threads = True
    upstream_port = upstream.server_address[1]
    ut = threading.Thread(target=upstream.serve_forever, daemon=True)
    ut.start()
    proxy = d.DesignHTTPServer(
        ("127.0.0.1", 0), d.Router([("127.0.0.1", upstream_port)]), "/tmp/userdata")
    proxy_port = proxy.server_address[1]
    pt = threading.Thread(target=proxy.serve_forever, daemon=True)
    pt.start()
    try:
        before = len(_design_events())
        sock = socket.create_connection(("127.0.0.1", proxy_port), timeout=5)
        sock.sendall(b"GET /view?filename=out.png&type=output HTTP/1.1\r\n"
                     b"Host: 127.0.0.1\r\nConnection: close\r\n\r\n")
        time.sleep(0.3)                      # 让反代真的开始往回灌字节
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
        sock.close()                         # RST：对端再写就是 EPIPE / ECONNRESET

        fresh = []
        deadline = time.time() + 5
        while time.time() < deadline:
            fresh = _design_events()[before:]
            if any(e.get("msg") == "client.disconnected" for e in fresh):
                break
            time.sleep(0.05)
        msgs = [e.get("msg") for e in fresh]
        assert "client.disconnected" in msgs, f"客户端取消没有被记下来：{msgs}"
        assert "upstream.error" not in msgs, f"客户端取消被误判成上游故障：{msgs}"
        hit = next(e for e in fresh if e.get("msg") == "client.disconnected")
        assert hit["lvl"] == "info" and hit["data"]["status"] == 200, hit
    finally:
        proxy.shutdown()
        proxy.server_close()
        upstream.shutdown()
        upstream.server_close()
        pt.join(timeout=3)
        ut.join(timeout=3)


def make_h3_official():
    sg_id = "subgraph-h3"
    graph = {
        "nodes": [{"id": 105, "type": sg_id, "widgets_values": [
            "prompt", "1:1 (Square)", "快速预览 0.4 MP / Preview", "5", 123]}],
        "links": [],
        "definitions": {"subgraphs": [{
            "id": sg_id,
            "nodes": [
                {"id": 6, "type": "UNETLoader",
                 "widgets_values": [d.H3_MODEL_SWAPS[6][1], "default"],
                 "widgets_values_named": {"unet_name": d.H3_MODEL_SWAPS[6][1]}},
                {"id": 13, "type": "CLIPLoader",
                 "widgets_values": [d.H3_MODEL_SWAPS[13][1], "minimax", "default"]},
                {"id": 11, "type": "VAELoader",
                 "widgets_values": ["minimax_h3_video_vae_fp16.safetensors"]},
            ],
        }]},
    }
    official = {"id": TEST_I2V_ID, "graph": graph}
    zh = {"displayName": "H3", "shortDesc": "短", "longDesc": "长",
          "tags": ["满血"], "tagIds": ["bf16"], "attributions": [],
          "modelDependencies": [{"name": "official.safetensors", "directory": "vae"}],
          "recommendation": {"systemMemoryBytes": 1}}
    en = {**zh, "displayName": "H3 Full", "shortDesc": "short", "longDesc": "long",
          "tags": ["BF16"], "source": "official", "installed": False,
          "selectable": False, "readiness": "missing", "reason": "not installed",
          "dependencyAvailability": []}
    attribution = {"id": "base", "role": "base_model", "sourceKind": "minimax_official",
                   "url": "https://example.com/model", "modified": False, "licenses": []}
    zh["attributions"] = [{**attribution, "name": "基础模型"}]
    en["attributions"] = [{**attribution, "name": "Base model"}]
    return official, zh, en


def enable_test_i2v(data, official, zh, en, apply, official_sha):
    return d.enable_h3_workflow(
        data, TEST_I2V_ID, official, zh, en, apply, official_sha,
        TEST_I2V["sourceSha256"], TEST_I2V["filename"], TEST_I2V["rootWidgets"])


def test_h3_install_is_hashed_idempotent_and_reversible():
    official, zh, en = make_h3_official()
    official_sha = d.graph_sha256(official["graph"])
    with tempfile.TemporaryDirectory() as root:
        data = os.path.join(root, "data")
        other = {"local_workflow_id": "user:other", "metadata": {"id": "template:other"}}
        d.atomic_json(os.path.join(data, "featured-workflow-installs.json"),
                      {"template:other": other})

        plan = enable_test_i2v(data, official, zh, en, False, official_sha)
        assert plan["changed"] is True and plan["applied"] is False
        assert not os.path.exists(plan["workflowPath"])

        result = enable_test_i2v(data, official, zh, en, True, official_sha)
        assert result["applied"] is True
        assert os.path.basename(result["workflowPath"]) == "design-h3-full-i2v-remote.json"
        entry = d.read_json(result["installsPath"])[TEST_I2V_ID]
        assert entry["local_workflow_id"] == result["localWorkflowId"]
        assert entry["graph_sha256"] == result["graphSha256"]
        assert entry["source_sha256"] == TEST_I2V["sourceSha256"]
        assert entry["metadata"]["displayName"] == {"zh": "H3", "en": "H3 Full"}
        assert entry["metadata"]["tags"][0]["label"]["en"] == "BF16"
        assert entry["metadata"]["attributions"][0]["url"] == {
            "zh": "https://example.com/model", "en": "https://example.com/model"}
        assert "source" not in entry["metadata"]
        assert "installed" not in entry["metadata"]

        stored = d.read_json(result["workflowPath"])
        root_widgets = stored["nodes"][0]["widgets_values"]
        assert root_widgets == ["prompt", "1:1 (Square)",
                                "快速预览 0.4 MP / Preview", "5", 123]
        loaders = stored["definitions"]["subgraphs"][0]["nodes"]
        assert loaders[0]["widgets_values"][0] == d.H3_MODEL_SWAPS[6][2]
        assert loaders[0]["widgets_values_named"]["unet_name"] == d.H3_MODEL_SWAPS[6][2]
        assert loaders[1]["widgets_values"][0] == d.H3_MODEL_SWAPS[13][2]

        again = enable_test_i2v(data, official, zh, en, True, official_sha)
        assert again["changed"] is False and again["applied"] is False
        status = d.h3_workflow_status(data, TEST_I2V_ID, TEST_I2V["filename"])
        assert status["mapped"] and status["mappingValid"] and status["graphMatches"]

        disabled = d.disable_h3_workflow(
            data, TEST_I2V_ID, TEST_I2V["filename"], True)
        assert disabled["removed"] is True
        installs = d.read_json(result["installsPath"])
        assert TEST_I2V_ID not in installs
        assert installs["template:other"] == other
        assert os.path.isfile(result["workflowPath"])


def test_h3_refuses_unknown_official_graph_and_modified_user_file():
    official, zh, en = make_h3_official()
    official_sha = d.graph_sha256(official["graph"])
    with tempfile.TemporaryDirectory() as root:
        try:
            enable_test_i2v(root, official, zh, en, False, "0" * 64)
        except d.DesignError:
            pass
        else:
            raise AssertionError("未知官方图哈希必须拒绝")

        result = enable_test_i2v(root, official, zh, en, True, official_sha)
        graph = d.read_json(result["workflowPath"])
        graph["nodes"][0]["widgets_values"][0] = "user edit"
        d.atomic_json(result["workflowPath"], graph)
        try:
            enable_test_i2v(root, official, zh, en, True, official_sha)
        except d.DesignError:
            pass
        else:
            raise AssertionError("已有用户修改不能被覆盖")


def test_h3_derive_supports_ref2va_and_unchanged_int8():
    official, _, _ = make_h3_official()
    nodes = official["graph"]["definitions"]["subgraphs"][0]["nodes"]
    unet = next(node for node in nodes if node["type"] == "UNETLoader")
    clip = next(node for node in nodes if node["type"] == "CLIPLoader")

    unet["widgets_values"][0] = "minimax_h3_ref2va_bf16.safetensors"
    unet["widgets_values_named"]["unet_name"] = unet["widgets_values"][0]
    derived = d.derive_h3_graph(official)
    assert unet["widgets_values"][0] == "minimax_h3_ref2va_bf16.safetensors"
    derived_unet = next(node for node in derived["definitions"]["subgraphs"][0]["nodes"]
                        if node["type"] == "UNETLoader")
    assert derived_unet["widgets_values"][0] == \
        "minimax_h3_ref2va_pruned_int8_convrot.safetensors"
    assert derived_unet["widgets_values_named"]["unet_name"] == \
        "minimax_h3_ref2va_pruned_int8_convrot.safetensors"

    unet["widgets_values"][0] = "minimax_h3_ref2va_pruned_int8_convrot.safetensors"
    unet["widgets_values_named"]["unet_name"] = unet["widgets_values"][0]
    clip["widgets_values"][0] = "qwen3vl_32b_minimax_h3_nvfp4_awq.safetensors"
    assert d.derive_h3_graph(official) == official["graph"]
    assert len(d.H3_VARIANTS) == 15
    assert len({item["filename"] for item in d.H3_VARIANTS.values()}) == 15
    assert len(d.MEDIA_VARIANTS) == 13
    assert len(d.DESIGN_VARIANTS) == 28
    assert len({item["filename"] for item in d.DESIGN_VARIANTS.values()}) == 28
    assert d.derive_h3_graph(official, 5, False) == official["graph"]


def test_h3_preflight_placeholders_are_marked_and_only_own_files_removed():
    with tempfile.TemporaryDirectory() as root:
        models = os.path.join(root, "userdata", "models")
        os.makedirs(models)
        config_path = os.path.join(root, "model-paths.json")
        d.atomic_json(config_path, {
            "schemaVersion": 1, "directories": [models],
            "activeDirectory": models, "managedDataDirectory": models,
        })
        preexisting = os.path.join(
            root, d.H3_PREFLIGHT_DIRNAME,
            d.H3_OFFICIAL_DEPENDENCIES[0][0], d.H3_OFFICIAL_DEPENDENCIES[0][1])
        os.makedirs(os.path.dirname(preexisting))
        with open(preexisting, "wb") as fh:
            fh.write(b"not ours")

        plan = d.enable_h3_preflight(root, False)
        assert plan["changed"] and len(plan["wouldWrite"]) == len(d.DESIGN_ALL_DEPENDENCIES) - 1
        assert all(not os.path.exists(path) for path in plan["wouldWrite"])

        result = d.enable_h3_preflight(root, True)
        assert result["applied"] is True
        states = {item["name"]: item["state"] for item in result["files"]}
        assert states[d.H3_OFFICIAL_DEPENDENCIES[0][1]] == "preexisting"
        for _, name in d.DESIGN_ALL_DEPENDENCIES[1:]:
            assert states[name] == "ours"
        with open(preexisting, "rb") as fh:
            assert fh.read() == b"not ours"
        config = d.read_json(config_path)
        assert config["directories"] == [models, d.preflight_model_root(root)]
        assert config["activeDirectory"] == models
        assert os.path.isfile(result["backupPath"])

        again = d.enable_h3_preflight(root, True)
        assert again["changed"] is False and again["applied"] is False

        disabled = d.disable_h3_preflight(root, True)
        assert len(disabled["removedFiles"]) == len(d.DESIGN_ALL_DEPENDENCIES) - 1
        assert disabled["preexistingKept"] == [preexisting]
        with open(preexisting, "rb") as fh:
            assert fh.read() == b"not ours"
        assert d.read_json(config_path)["directories"] == [models]


def test_design_service_plist_runs_managed_copy_not_repo():
    """常驻服务的 TCC 边界：launchd 起的进程读不了 ~/Documents，所以必须跑状态根下的副本。"""
    sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
    import ctl as C
    import plistlib
    job = C.design_service_plist()
    script = job["ProgramArguments"][1]
    assert script == os.path.join(C.DESIGN_SERVICE_DIR, "design_proxy.py")
    assert not script.startswith(C.ROOT + os.sep), "plist 绝不能指仓库路径（launchd 没有文稿授权）"
    assert job["ProgramArguments"][-1] == "serve"      # 路径在运行时解析，不钉 --data-dir
    assert job["RunAtLoad"] is True and job["KeepAlive"] is True
    assert job["ThrottleInterval"] == 15
    assert job["EnvironmentVariables"] == {"HUB_PLUGIN_DATA_DIR": C.DESIGN_DATA_DIR}
    assert job["StandardOutPath"].startswith(C.DESIGN_DATA_DIR)
    assert job["StandardErrorPath"].startswith(C.DESIGN_DATA_DIR)
    # design_proxy.py 会 import shim，副本目录里两份都得在
    assert set(C.DESIGN_SERVICE_FILES) == {"design_proxy.py", "shim.py"}
    assert (plistlib.loads(plistlib.dumps(job, fmt=plistlib.FMT_XML))["Label"]
            == C.DESIGN_SERVICE_LABEL)


def test_design_service_files_are_content_bound_and_syncable():
    """launchd 只会闷头跑旧副本，所以漂移必须能判出来、也必须能一键刷新。"""
    sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
    import ctl as C
    assert C.design_service_drift() == sorted(C.DESIGN_SERVICE_FILES)   # 还没装 → 全缺
    assert sorted(C.deploy_design_service_files()) == sorted(C.DESIGN_SERVICE_FILES)
    assert C.design_service_drift() == []
    for name in C.DESIGN_SERVICE_FILES:
        assert os.stat(os.path.join(C.DESIGN_SERVICE_DIR, name)).st_mode & 0o777 == 0o600
    with open(os.path.join(C.DESIGN_SERVICE_DIR, "shim.py"), "a", encoding="utf-8") as fh:
        fh.write("\n# 旧副本\n")
    assert C.design_service_drift() == ["shim.py"]
    os.remove(os.path.join(C.DESIGN_SERVICE_DIR, "design_proxy.py"))
    assert set(C.design_service_drift()) == {"design_proxy.py", "shim.py"}
    C.deploy_design_service_files()
    assert C.design_service_drift() == []


def test_design_proxy_pids_sees_managed_copy_too():
    """进程判据：仓库副本与状态根副本都要认。别改回 pgrep —— 它用 POSIX ERE，
    `(?:a|b)` 编译失败，判据会恒空（design-down 就不让位，两边抢 18188）。"""
    import time
    sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
    import ctl as C
    probe = tempfile.mkdtemp(prefix="h3_design_pid_probe_")
    script = os.path.join(probe, "design_proxy.py")
    with open(script, "w", encoding="utf-8") as fh:
        fh.write("import time\nwhile True: time.sleep(0.05)\n")
    proc = subprocess.Popen([sys.executable, script])
    try:
        bad = subprocess.run(["pgrep", "-f", r"(?:probe)/design_proxy\.py"],
                             capture_output=True, text=True)
        assert bad.returncode != 0 and "Cannot compile" in (bad.stderr or "")
        found = []
        for _ in range(60):
            found = C.script_pids([script])
            if found:
                break
            time.sleep(0.05)
        assert found == [proc.pid]
        targets = {os.path.realpath(p) for p in
                   C.design_proxy_pid_targets()}
        assert os.path.realpath(C.DESIGN_PROXY_SRC) in targets
        assert (len(targets) == 2 and
                os.path.realpath(os.path.join(C.DESIGN_SERVICE_DIR, "design_proxy.py")) in targets)
    finally:
        proc.kill()
        proc.wait()


def _write_bundle(plugin_dir: str, target: str, version: str, build_id: str) -> None:
    hub = os.path.join(plugin_dir, "hub")
    os.makedirs(hub, exist_ok=True)
    with open(os.path.join(hub, "backend-bundle.json"), "w", encoding="utf-8") as fh:
        json.dump({"schemaVersion": 1, "targets": {target: {
            "bundle": {"version": version, "buildId": build_id, "target": target}}}}, fh)


def test_design_bundle_state_judges_upgrade_like_prepare_state():
    """`doctor`/`design-status` 的 bundle↔安装态判据必须和 `prepare_state()` 的拒绝闸一致：
    升级客户端后 18188 照样应答，只有这一发能看出安装态还钉在旧 bundle 上。"""
    sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
    import ctl as C
    root = tempfile.mkdtemp(prefix="h3_design_bundle_")
    plugin, data = os.path.join(root, "app"), os.path.join(root, "data")
    _write_bundle(plugin, "darwin-arm64", "0.1.15", "build-20261113085225")
    info = C.design_proxy.prepare_state(data, "", plugin, "darwin-arm64")
    st = C.design_bundle_state(data, plugin, "darwin-arm64")
    assert st["drift"] is False and st["bundle"] == ("0.1.15", "darwin-arm64", "build-20261113085225")
    assert st["current"] == st["bundle"] and st["managedBy"] == C.design_proxy.MARKER
    assert info["directory"] == C.design_proxy.backend_directory("0.1.15", "build-20261113085225",
                                                                "darwin-arm64")

    # 客户端升级：bundle 三元组变了，安装态还是旧的
    _write_bundle(plugin, "darwin-arm64", "0.2.0", "build-20270101000000")
    st = C.design_bundle_state(data, plugin, "darwin-arm64")
    assert st["drift"] is True and st["bundle"][0] == "0.2.0"
    assert "purge-state" in st["note"] and "status-all" in st["note"]
    try:                                    # 两边必须同时说「不行」，不能一边 WARN 一边放行
        C.design_proxy.prepare_state(data, "", plugin, "darwin-arm64")
        raise AssertionError("prepare_state 应在 bundle 漂移时拒绝接管")
    except C.design_proxy.DesignError as exc:
        assert "拒绝覆盖" in str(exc)


def test_design_bundle_state_survives_missing_bundle():
    """客户端没装/换了路径：bundle 读不到要报出来（doctor 转 WARN），但不能抛异常。"""
    sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
    import ctl as C
    root = tempfile.mkdtemp(prefix="h3_design_nobundle_")
    st = C.design_bundle_state(os.path.join(root, "data"), os.path.join(root, "gone"), "darwin-arm64")
    assert st["bundle"] is None and st["drift"] is False and "gone" in st["note"]


def test_design_proxy_bind_failure_is_an_error_event():
    """端口被占必须落 error 事件：LaunchAgent 会每 15 s 重试，只打 stderr 就等于静默失败。"""
    sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
    import ctl as C
    import socket
    import subprocess
    probe = tempfile.mkdtemp(prefix="h3_design_bind_")
    squat = socket.socket()
    squat.bind(("127.0.0.1", 0))
    squat.listen(1)
    port = squat.getsockname()[1]
    proc = subprocess.run([sys.executable, C.DESIGN_PROXY_SRC, "serve", "--port", str(port),
                           "--data-dir", probe], capture_output=True, text=True, timeout=60)
    try:
        assert proc.returncode == 1, proc.stderr[-400:]
        assert "绑不上" in proc.stderr
        log = os.path.join(probe, "design-proxy.jsonl")
        rows = [json.loads(line) for line in open(log, encoding="utf-8")] if os.path.isfile(log) else []
        bad = [r for r in rows if r.get("msg") == "bind_failed"]
        assert len(bad) == 1 and bad[0]["lvl"] == "error" and bad[0]["data"]["port"] == port
        assert not [r for r in rows if r.get("msg") == "start"]     # 没绑上就别装作起来了
    finally:
        squat.close()


def test_design_status_reports_bundle_drift_without_crashing():
    """`design-status` 的两条视图（--json 与文本）都要带上 bundle↔安装态：
    升级客户端后 18188 照常应答，只有这一发能说清安装态是旧的。"""
    sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
    import argparse
    import contextlib
    import io
    import ctl as C
    root = tempfile.mkdtemp(prefix="h3_design_status_")
    plugin, data = os.path.join(root, "app"), os.path.join(root, "data")
    _write_bundle(plugin, "darwin-arm64", "9.9.9", "build-19700101000000")
    C.design_proxy.prepare_state(data, "", plugin, "darwin-arm64")
    _write_bundle(plugin, "darwin-arm64", "9.9.10", "build-19700102000000")   # 客户端升级
    args = argparse.Namespace(data_dir=data, install_dir="", plugin_dir=plugin, port=1, json=True)
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        assert C.do_design_status(args) == 0
    got = json.loads(buf.getvalue())
    assert got["bundle"]["drift"] is True and got["bundle"]["bundle"][0] == "9.9.10"
    assert got["bundle"]["current"][0] == "9.9.9"
    args.json = False
    text = io.StringIO()
    with contextlib.redirect_stdout(text):
        assert C.do_design_status(args) == 0
    assert "app bundle ↔ 安装态" in text.getvalue()


def _ws_text(obj) -> bytes:
    """一个未掩码的服务端文本帧（上游 → 浏览器那一路的形状）；_ws_note 认的是 `"type": "`。"""
    body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
    assert len(body) < 126, "测试帧要短到单字节长度"
    return b"\x81" + bytes([len(body)]) + body


WS_PATHS: list = []          # 上游收到的 /ws 握手：用来验探针那条的 clientId 前缀


class FrameUpstream(BaseHTTPRequestHandler):
    """推真 WS 帧的假上游：既验「转写字节一个不改」，也验帧按 prompt_id 归属。"""

    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        pass

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        self.rfile.read(length)
        body = json.dumps({"prompt_id": "p1", "number": 1, "node_errors": {}}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if (self.headers.get("Upgrade") or "").lower() != "websocket":
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        self.close_connection = True
        WS_PATHS.append(self.path)
        self.send_response(101)
        self.send_header("Upgrade", "websocket")
        self.send_header("Connection", "Upgrade")
        self.end_headers()
        self.wfile.flush()
        for frame in FRAMES:
            self.connection.sendall(frame)
        time.sleep(0.3)                      # 让代理的旁路线程有机会读完最后一块


FRAMES = (
    # 真 ComfyUI 的推帧顺序：executing(node) → progress… → executing(null) 收线
    _ws_text({"type": "executing", "data": {"node": "12", "prompt_id": "p1"}}),
    _ws_text({"type": "progress", "data": {"value": 3, "max": 20, "node": "12", "prompt_id": "p1"}}),
    # 同一台卡上别人 job 的帧（三张 4090 是共用的）：不许算成我们这次的进度，
    # 也不许因为它们排在后面就把我们那一帧顶掉
    _ws_text({"type": "progress", "data": {"value": 9, "max": 10, "node": "77", "prompt_id": "other"}}),
    _ws_text({"type": "status", "data": {"status": {"exec_info": {"queue_remaining": 2}},
                                         "prompt_id": "p1"}}),
    # 收线帧：别人的 job 也会推 node:null，归属必须在去重之前判
    _ws_text({"type": "executing", "data": {"node": None, "prompt_id": "other"}}),
    _ws_text({"type": "executing", "data": {"node": None, "prompt_id": "p1"}}),
)


def _msgs(path: str):
    """事件文件可能还没被创建（一条都没发）→ 读之前先判存在。"""
    if not os.path.exists(path):
        return []
    return [json.loads(x)["msg"] for x in open(path, encoding="utf-8")]


def _rows(path: str, want: int, tries: float = 5.0):
    """记账发生在响应**之后**（观察不许拖慢转发）→ 读台账要等到行数够。"""
    end = time.time() + tries
    while True:
        rows = ([json.loads(x) for x in open(path, encoding="utf-8")]
                if os.path.exists(path) else [])
        if len(rows) >= want or time.time() > end:
            return rows


def test_generation_tally_and_ws_tap_are_read_only():
    """[帧]/[账]：POST /prompt 落 submit 行并把 prompt_id 交给旁路；帧按 prompt_id 归属；
    收到 node:null 才落 finish 行（remote_s / samples = 同类 p50/p90 的原料）。"""
    root = tempfile.mkdtemp(prefix="h3_design_tally_")
    data = os.path.join(root, "data")
    os.makedirs(data)
    log = os.path.join(data, "events.jsonl")
    real_ev, real_active, real_attr = d.ev, dict(d.GEN_ACTIVE), dict(d.GEN_ATTR)
    d.GEN_ACTIVE.clear()
    d.GEN_ATTR.clear()
    # 这一项只验隧道旁路：探针会往同一条流上再要一份帧，事件计数就成了两条源混算
    real_probe, d.probe_generation = d.probe_generation, (lambda *a: None)
    d.ev = d.shim.make_emitter(log, "design", "local.design.proxy")
    upstream = ThreadingHTTPServer(("127.0.0.1", 0), FrameUpstream)
    upstream.daemon_threads = True
    up_port = upstream.server_address[1]
    threading.Thread(target=upstream.serve_forever, daemon=True).start()
    proxy = d.DesignHTTPServer(("127.0.0.1", 0),
                               d.Router([("127.0.0.1", up_port)], data), "/tmp/managed-userdata")
    proxy_port = proxy.server_address[1]
    threading.Thread(target=proxy.serve_forever, daemon=True).start()
    try:
        body = json.dumps({"client_id": "c1", "prompt": {"12": {"class_type": "KSampler",
                                                               "inputs": {"seed": 1}}}}).encode()
        status, _, raw = request(proxy_port, "POST", "/prompt", body,
                                 {"Content-Type": "application/json"})
        assert status == 200 and json.loads(raw)["prompt_id"] == "p1", raw[:200]
        rows = _rows(d.generations_path(data), 1)
        assert [r["ev"] for r in rows] == ["submit"], rows
        sig = d.shim.workflow_signature(json.loads(body))
        assert len(sig) == 16 and rows[0]["sig"] == sig and rows[0]["promptId"] == "p1"
        assert os.stat(d.generations_path(data)).st_mode & 0o777 == 0o600

        client = socket.create_connection(("127.0.0.1", proxy_port), timeout=5)
        client.settimeout(5)
        client.sendall(b"GET /ws?clientId=c1 HTTP/1.1\r\nHost: 127.0.0.1\r\n"
                       b"Upgrade: websocket\r\nConnection: Upgrade\r\n"
                       b"Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\n"
                       b"Sec-WebSocket-Version: 13\r\n\r\n")
        head = b""
        while b"\r\n\r\n" not in head:
            head += client.recv(4096)
        assert head.startswith(b"HTTP/1.1 101"), head[:120]
        # 上游可能在客户端读到 101 之前就把帧推完了 → 「头之后的字节」才是可比对的那段
        frames = b"".join(FRAMES)
        got = head.split(b"\r\n\r\n", 1)[1]
        while len(got) < len(frames):
            block = client.recv(65536)
            if not block:
                break
            got += block
        client.close()
        # 客户端拿到的字节必须与上游推的完全一致：旁路只读，不改转写
        assert got == frames, (len(got), len(frames))
        time.sleep(0.4)                     # 旁路线程比客户端慢半拍是允许的

        def _evs():
            return ([json.loads(x) for x in open(log, encoding="utf-8")]
                    if os.path.exists(log) else [])

        end = time.time() + 5.0
        while not [e for e in _evs() if e["msg"] == "generation.finish"] and time.time() < end:
            time.sleep(0.05)                # 记账在转发之后，不在响应之前
        evs = _evs()
        msgs = [e["msg"] for e in evs]
        assert "prompt.submitted" in msgs
        prog = [e for e in evs if e["msg"] == "remote.progress"]
        assert len(prog) == 1 and prog[0]["data"]["prompt_id"] == "p1", prog
        assert prog[0]["data"]["value"] == 3 and prog[0]["data"]["via"] == "design-tunnel"
        stat = [e for e in evs if e["msg"] == "remote.status"]
        assert len(stat) == 1 and stat[0]["data"]["queue_remaining"] == 2
        done = [e for e in evs if e["msg"] == "remote.executing"]
        # 多个 WS frame 可能被 TCP 合并或拆开，诊断事件条数不固定；收线归属与 finish 台账才是判据。
        assert done and done[-1]["data"]["node"] is None, done
        assert all(e["data"]["prompt_id"] == "p1" for e in done), done
        fin = _rows(d.generations_path(data), 2)[1:]
        assert len(fin) == 1 and fin[0]["ev"] == "finish" and fin[0]["phase"] == "executed"
        assert fin[0]["promptId"] == "p1" and fin[0]["sig"] == sig
        assert fin[0]["samples"] == [3, 20] and fin[0]["node"] == "12"
        assert 0 <= fin[0]["remote_s"] < 30
        assert "p1" not in d.GEN_ACTIVE          # 收线即出「在飞」表
        assert "p1" in d.GEN_ATTR                # 但归属还要留一会儿：同一条流的迟到帧仍要认
    finally:
        d.ev, d.GEN_ACTIVE, d.GEN_ATTR = real_ev, real_active, real_attr
        d.probe_generation = real_probe
        proxy.shutdown()
        proxy.server_close()
        upstream.shutdown()
        upstream.server_close()


def test_prompt_submission_is_recorded_when_response_write_disconnects():
    """上游已 200、回写时客户端断开：submit/prompt 映射/探针仍要建立，不能随 return 丢掉。"""
    with tempfile.TemporaryDirectory() as data:
        log = os.path.join(data, "events.jsonl")
        real_ev, real_active, real_attr = d.ev, dict(d.GEN_ACTIVE), dict(d.GEN_ATTR)
        real_probe = d.probe_generation
        d.GEN_ACTIVE.clear()
        d.GEN_ATTR.clear()
        d.ev = d.shim.make_emitter(log, "design", "local.design.proxy")
        probed = []
        probe_started = threading.Event()

        def fake_probe(upstream, data_dir, prompt_id):
            probed.append((upstream, data_dir, prompt_id))
            probe_started.set()

        d.probe_generation = fake_probe
        try:
            body = json.dumps({"client_id": "c-abort", "prompt": {
                "45": {"class_type": "LoadImage", "inputs": {"image": "h3-ref.png"}},
                "38": {"class_type": "KSampler", "inputs": {"seed": 2876874496683744}},
            }}).encode()
            response_raw = b'{"prompt_id":"p-broken-pipe","number":1,"node_errors":{}}'

            class FakeResponse:
                status = 200
                reason = "OK"

                def read(self):
                    return response_raw

            class FakeConnection:
                def __init__(self):
                    self.closed = False
                    self.requests = []

                def request(self, method, path, body=None, headers=None):
                    self.requests.append((method, path, body, headers))

                def getresponse(self):
                    return FakeResponse()

                def close(self):
                    self.closed = True

            conn = FakeConnection()
            router = d.Router([("127.0.0.1", 8001)], data)
            handler = object.__new__(d.Handler)
            handler.server = types.SimpleNamespace(
                router=router, note_prompt_accepted=lambda: None,
                static_cache=d.StaticCache())
            handler.command = "POST"
            handler.path = "/prompt"
            handler.headers = {"Content-Type": "application/json"}
            handler.close_connection = False
            handler._response_started = True
            handler.wfile = types.SimpleNamespace(closed=False)
            handler._body = lambda: body
            handler._stage_prompt_media = lambda idx, request_json: None
            handler._upstream = lambda idx: (conn, router.upstreams[idx])
            handler._headers = lambda: {}

            def disconnect(resp, data):
                raise BrokenPipeError("client gone")

            handler._send_response = disconnect
            handler._handle()

            assert handler.close_connection is True and conn.closed is True
            assert router.prompts["p-broken-pipe"] == 0
            rows = _rows(d.generations_path(data), 1)
            assert [r["ev"] for r in rows] == ["submit"], rows
            assert rows[0]["promptId"] == "p-broken-pipe"
            assert rows[0]["upstream"] == "127.0.0.1:8001"
            sig = d.shim.workflow_signature(json.loads(body))
            assert rows[0]["sig"] == sig
            assert probe_started.wait(2), "断管后仍须启动只读 WS 探针"
            assert probed == [(("127.0.0.1", 8001), data, "p-broken-pipe")]

            events = [json.loads(line) for line in open(log, encoding="utf-8") if line.strip()]
            disconnected = next(e for e in events if e.get("msg") == "client.disconnected")
            assert disconnected["data"]["prompt_id"] == "p-broken-pipe"
            assert disconnected["data"]["sig"] == sig
            assert not [e for e in events if e.get("msg") == "upstream.error"]
        finally:
            d.ev, d.GEN_ACTIVE, d.GEN_ATTR = real_ev, real_active, real_attr
            d.probe_generation = real_probe


def test_generation_tally_ignores_failures_and_unattributable_frames():
    """[账] 的另一半：提交失败/没有 prompt_id 不落账；没提交过的帧一条都不算我们的。"""
    with tempfile.TemporaryDirectory() as data:
        log = os.path.join(data, "events.jsonl")
        real_ev, real_active, real_attr = d.ev, dict(d.GEN_ACTIVE), dict(d.GEN_ATTR)
        d.GEN_ACTIVE.clear()
        d.GEN_ATTR.clear()
        d.ev = d.shim.make_emitter(log, "design", "local.design.proxy")
        try:
            req = {"prompt": {"1": {"class_type": "EmptyLatentImage", "inputs": {}}}}
            assert d.observe_prompt(data, 400, req, {"error": "bad graph"}, "u:8000") is None
            assert d.observe_prompt(data, 200, req, {"node_errors": {}}, "u:8000") is None
            assert not os.path.exists(d.generations_path(data))

            seen = d.ws_seen(data)
            for frame in FRAMES:
                d.ws_note(data, seen, frame)          # 一次都没提交 → 全部帧都不是我们的
            assert not os.path.exists(d.generations_path(data))
            msgs = _msgs(log)
            assert not [m for m in msgs if m.startswith("remote.")]

            got = d.observe_prompt(data, 200, req, {"prompt_id": "p9"}, "u:8001")
            assert got and got[0] == "p9"
            seen = d.ws_seen(data)
            d.ws_note(data, seen, b"\x81\x05garbage")   # 畸形帧：丢掉，不掀翻转发
            d.ws_note(data, seen, b"not a frame at all")
            msgs = _msgs(log)
            assert msgs.count("prompt.submitted") == 1
            assert not [m for m in msgs if m.startswith("remote.") or m == "generation.finish"]
        finally:
            d.ev, d.GEN_ACTIVE, d.GEN_ATTR = real_ev, real_active, real_attr


def test_probe_is_the_second_eye_when_the_browser_ws_is_gone():
    """③ 段的第二条只读证据：浏览器那条 /ws 没开/断了，探针仍要给出采样与收线。

    规矩与通路 1 同一条：只读、clientId 用 h3d-probe 前缀（永不进亲和表）、
    收线即关（不靠 idle）、别人 job 的帧按 prompt_id 滤掉、绝不写通路 1 的 STATS。"""
    root = tempfile.mkdtemp(prefix="h3_design_probe_")
    data = os.path.join(root, "data")
    os.makedirs(data)
    log = os.path.join(data, "events.jsonl")
    real_ev, real_active, real_attr = d.ev, dict(d.GEN_ACTIVE), dict(d.GEN_ATTR)
    real_probes, stats_before = dict(d.shim._probes), dict(d.shim.STATS)
    d.GEN_ACTIVE.clear()
    d.GEN_ATTR.clear()
    d.shim._probes.clear()
    WS_PATHS.clear()
    d.ev = d.shim.make_emitter(log, "design", "local.design.proxy")
    upstream = ThreadingHTTPServer(("127.0.0.1", 0), FrameUpstream)
    upstream.daemon_threads = True
    up_port = upstream.server_address[1]
    threading.Thread(target=upstream.serve_forever, daemon=True).start()
    proxy = d.DesignHTTPServer(("127.0.0.1", 0),
                               d.Router([("127.0.0.1", up_port)], data), "/tmp/managed-userdata")
    proxy_port = proxy.server_address[1]
    threading.Thread(target=proxy.serve_forever, daemon=True).start()
    try:
        body = json.dumps({"client_id": "c1", "prompt": {"12": {"class_type": "KSampler",
                                                               "inputs": {"seed": 1}}}}).encode()
        status, _, raw = request(proxy_port, "POST", "/prompt", body,
                                 {"Content-Type": "application/json"})
        assert status == 200 and json.loads(raw)["prompt_id"] == "p1", raw[:200]
        # 一条 /ws 都没开 → 下面这些帧只可能来自探针自己那条流
        end = time.time() + 15.0
        evs = []
        while time.time() < end:
            if os.path.exists(log):
                evs = [json.loads(x) for x in open(log, encoding="utf-8")]
                if [e for e in evs if e["msg"] == "ws.probe_closed"]:
                    break
            time.sleep(0.05)
        msgs = [e["msg"] for e in evs]
        assert "ws.probe_open" in msgs and "ws.probe_closed" in msgs, msgs
        assert all(e.get("src") == "design" for e in evs), msgs   # 旁路只落 Design 那份日志
        assert any("clientId=h3d-probe-p1" in p for p in WS_PATHS), WS_PATHS
        done = [e for e in evs if e["msg"] == "ws.probe_closed"][-1]
        # 收线才关：prompt_done（或上游先断）都算收线，idle/max_life 才是探针自己漏了
        assert done["data"]["why"] in ("prompt_done", "closed_by_remote"), done
        assert done["data"]["secs"] < 60, done
        prog = [e for e in evs if e["msg"] == "remote.progress"]
        assert len(prog) == 1 and prog[0]["data"]["prompt_id"] == "p1", prog
        assert prog[0]["data"]["via"] == "design-probe" and prog[0]["data"]["value"] == 3, prog
        stat = [e for e in evs if e["msg"] == "remote.status"]
        assert len(stat) == 1 and stat[0]["data"]["queue_remaining"] == 2, stat
        assert not [e for e in evs if (e.get("data") or {}).get("prompt_id") == "other"], \
            "同一张卡上别人 job 的帧不许进这次的时间线"
        rows = _rows(d.generations_path(data), 2)
        assert [r["ev"] for r in rows] == ["submit", "finish"], rows   # 两条源也只落一行 finish
        assert rows[1]["phase"] == "executed" and rows[1]["samples"] == [3, 20]
        assert rows[1]["node"] == "12" and rows[1]["promptId"] == "p1"
        assert d.shim._probes == {}, "探针表必须清空，否则并发上限会被自己吃满"
        assert d.shim.STATS == stats_before, "Design 的探针不许写通路 1 的计数器"
        assert "p1" not in d.GEN_ACTIVE and "p1" in d.GEN_ATTR
    finally:
        d.ev, d.GEN_ACTIVE, d.GEN_ATTR = real_ev, real_active, real_attr
        d.shim._probes.clear()
        d.shim._probes.update(real_probes)
        proxy.shutdown()
        proxy.server_close()
        upstream.shutdown()
        upstream.server_close()


def test_prompt_media_refs_only_accepts_loader_inputs_and_safe_local_paths():
    request_json = {"prompt": {
        "1": {"class_type": "LoadImage", "inputs": {"image": "h3-ref.png"}},
        "2": {"class_type": "LoadVideo", "inputs": {"file": "h3-ref.mp4"}},
        "3": {"class_type": "LoadAudio", "inputs": {"audio": "h3-ref.wav"}},
        "4": {"class_type": "UNETLoader", "inputs": {"unet_name": "model.safetensors"}},
        "5": {"class_type": "LoadImage", "inputs": {"image": "../../outside.png"}},
        "6": {"class_type": "LoadImage", "inputs": {"image": "clip.png [output]"}},
    }}
    assert d.prompt_media_refs(request_json) == [
        "h3-ref.png", "h3-ref.mp4", "h3-ref.wav"]
    with tempfile.TemporaryDirectory() as root:
        os.makedirs(os.path.join(root, "input"))
        assert d.local_media_path(root, "h3-ref.png") == ""
        outside = os.path.join(os.path.dirname(root), os.path.basename(root) + "-outside.png")
        with open(outside, "wb") as fh:
            fh.write(b"outside")
        try:
            assert d.local_media_path(root, "../../outside.png") == ""
        finally:
            os.remove(outside)


def test_prompt_stages_local_gateway_media_before_forwarding_and_skips_existing():
    class MediaUpstream(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt, *args):
            pass

        def _json(self, status, value):
            raw = json.dumps(value).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(raw)

        def do_HEAD(self):
            query = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
            name = (query.get("filename") or [""])[0]
            self.server.head_requests.append(name)
            self._json(200 if name in self.server.media else 404, {})

        def do_POST(self):
            path = self.path.split("?", 1)[0]
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length)
            if path == "/upload/image":
                match = re.search(br'name="image"; filename="([^"]+)"', raw)
                assert match, raw[:500]
                name = match.group(1).decode()
                self.server.uploads.append((name, raw))
                self.server.media.add(name)
                self._json(200, {"name": name, "subfolder": "", "type": "input"})
                return
            assert path == "/prompt", path
            self.server.prompts += 1
            self._json(200, {"prompt_id": "p-media", "number": 1, "node_errors": {}})

    root = tempfile.mkdtemp(prefix="h3_design_media_")
    userdata = os.path.join(root, "userdata")
    input_dir = os.path.join(userdata, "input")
    os.makedirs(input_dir)
    payloads = {"h3-ref.png": b"PNG-TEST", "h3-ref.mp4": b"MP4-TEST", "h3-ref.wav": b"WAV-TEST"}
    for name, payload in payloads.items():
        with open(os.path.join(input_dir, name), "wb") as fh:
            fh.write(payload)

    upstream = ThreadingHTTPServer(("127.0.0.1", 0), MediaUpstream)
    upstream.daemon_threads = True
    upstream.media = set()
    upstream.uploads = []
    upstream.head_requests = []
    upstream.prompts = 0
    threading.Thread(target=upstream.serve_forever, daemon=True).start()
    proxy = None
    try:
        router = d.Router([("127.0.0.1", upstream.server_address[1])])
        proxy = d.DesignHTTPServer(("127.0.0.1", 0), router, userdata)
        threading.Thread(target=proxy.serve_forever, daemon=True).start()
        prompt = {"1": {"class_type": "LoadImage", "inputs": {"image": "h3-ref.png"}},
                  "2": {"class_type": "LoadVideo", "inputs": {"file": "h3-ref.mp4"}},
                  "3": {"class_type": "LoadAudio", "inputs": {"audio": "h3-ref.wav"}},
                  "4": {"class_type": "LoadImage", "inputs": {"image": "remote-only.png"}}}
        body = json.dumps({"client_id": "c-media", "prompt": prompt}).encode()
        headers = {"Content-Type": "application/json"}
        status, _, raw = request(proxy.server_address[1], "POST", "/prompt", body, headers)
        assert status == 200, raw[:500]
        assert [name for name, _ in upstream.uploads] == list(payloads)
        assert all(payload in upload_raw for (name, upload_raw), payload
                   in zip(upstream.uploads, payloads.values()))
        assert upstream.prompts == 1
        assert router.files[("input", "", "h3-ref.png")] == 0

        status, _, raw = request(proxy.server_address[1], "POST", "/prompt", body, headers)
        assert status == 200, raw[:500]
        assert len(upstream.uploads) == 3, "HEAD 已确认存在的素材不应重复上传"
        assert upstream.prompts == 2
        assert upstream.head_requests.count("remote-only.png") == 0, "本地没有的文件交给上游判定"
    finally:
        if proxy is not None:
            proxy.shutdown()
            proxy.server_close()
        upstream.shutdown()
        upstream.server_close()


def test_prompt_media_stage_logs_step_timings_and_times_out_fast():
    """暂存分段插桩：成功时 prompt.media 带每步毫秒；上游卡在 TCP 时按
    MEDIA_STAGE_TIMEOUT 快速 504 + prompt.media.failed，不拖到 gateway 先放弃。"""
    class SlowHeadUpstream(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt, *args):
            pass

        def do_HEAD(self):
            time.sleep(1.5)
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def do_POST(self):
            self.server.requests.append(self.path)

    with tempfile.TemporaryDirectory() as data:
        log = os.path.join(data, "events.jsonl")
        userdata = os.path.join(data, "userdata")
        os.makedirs(os.path.join(userdata, "input"))
        with open(os.path.join(userdata, "input", "slow.png"), "wb") as fh:
            fh.write(b"PNG-SLOW")
        real_ev, real_timeout = d.ev, d.MEDIA_STAGE_TIMEOUT
        d.ev = d.shim.make_emitter(log, "design", "local.design.proxy")
        d.MEDIA_STAGE_TIMEOUT = 0.3
        upstream = ThreadingHTTPServer(("127.0.0.1", 0), SlowHeadUpstream)
        upstream.daemon_threads = True
        upstream.requests = []
        threading.Thread(target=upstream.serve_forever, daemon=True).start()
        proxy = None
        try:
            router = d.Router([("127.0.0.1", upstream.server_address[1])], data)
            proxy = d.DesignHTTPServer(("127.0.0.1", 0), router, userdata)
            threading.Thread(target=proxy.serve_forever, daemon=True).start()
            body = json.dumps({"client_id": "c-slow", "prompt": {
                "1": {"class_type": "LoadImage", "inputs": {"image": "slow.png"}}
            }}).encode()
            status, _, raw = request(proxy.server_address[1], "POST", "/prompt", body,
                                     {"Content-Type": "application/json"})
            assert status == 504, (status, raw[:200])
            # 失败体必须是 JSON：HTML 错误页到 Design 侧只剩「Unexpected token '<'」，
            # gateway 会把已确定的失败记成 PROVIDER_OUTCOME_UNKNOWN
            err_body = json.loads(raw.decode("utf-8"))
            assert err_body["error"]["type"] == "proxy_upstream_timeout", err_body
            assert err_body["error"]["status_code"] == 504
            assert "/prompt" in err_body["error"]["message"]
            assert err_body["node_errors"] == {}
            assert upstream.requests == [], "暂存超时后不应继续转发 /prompt"
            events = [json.loads(line) for line in open(log, encoding="utf-8") if line.strip()]
            failed = next(e for e in events if e.get("msg") == "prompt.media.failed")
            assert failed["lvl"] == "warn"
            assert failed["data"]["refs"][0]["ref"] == "slow.png"
            assert failed["data"]["refs"][0]["bytes"] == 8
            assert "err" in failed["data"]["refs"][0]
            assert failed["data"]["ms"] >= 250
            assert any(e.get("msg") == "upstream.error" for e in events)
        finally:
            d.ev, d.MEDIA_STAGE_TIMEOUT = real_ev, real_timeout
            if proxy is not None:
                proxy.shutdown()
                proxy.server_close()
            upstream.shutdown()
            upstream.server_close()

    # 快路径：每步耗时与动作进 prompt.media，转发照常
    class FastMediaUpstream(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt, *args):
            pass

        def do_HEAD(self):
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def do_POST(self):
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length)
            if self.path.split("?", 1)[0] == "/upload/image":
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", "49")
                self.end_headers()
                self.wfile.write(b'{"name":"fast.png","subfolder":"","type":"input"}')
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", "50")
            self.end_headers()
            self.wfile.write(b'{"prompt_id":"p-fast","number":1,"node_errors":{}}')

    with tempfile.TemporaryDirectory() as data:
        log = os.path.join(data, "events.jsonl")
        userdata = os.path.join(data, "userdata")
        os.makedirs(os.path.join(userdata, "input"))
        with open(os.path.join(userdata, "input", "fast.png"), "wb") as fh:
            fh.write(b"PNG-FAST")
        real_ev = d.ev
        d.ev = d.shim.make_emitter(log, "design", "local.design.proxy")
        upstream = ThreadingHTTPServer(("127.0.0.1", 0), FastMediaUpstream)
        upstream.daemon_threads = True
        threading.Thread(target=upstream.serve_forever, daemon=True).start()
        proxy = None
        try:
            router = d.Router([("127.0.0.1", upstream.server_address[1])], data)
            proxy = d.DesignHTTPServer(("127.0.0.1", 0), router, userdata)
            threading.Thread(target=proxy.serve_forever, daemon=True).start()
            body = json.dumps({"client_id": "c-fast", "prompt": {
                "1": {"class_type": "LoadImage", "inputs": {"image": "fast.png"}}
            }}).encode()
            status, _, raw = request(proxy.server_address[1], "POST", "/prompt", body,
                                     {"Content-Type": "application/json"})
            assert status == 200, (status, raw[:200])
            events = [json.loads(line) for line in open(log, encoding="utf-8") if line.strip()]
            media = next(e for e in events if e.get("msg") == "prompt.media")
            ref = media["data"]["refs"][0]
            assert ref["ref"] == "fast.png" and ref["action"] == "uploaded"
            assert isinstance(ref["head_ms"], int) and isinstance(ref["upload_ms"], int)
            assert isinstance(media["data"]["ms"], int)
            assert media["data"]["uploaded"] == ["fast.png"]
            # ① 与那次 /prompt 必须能连上：此刻还没有 prompt_id，只能带同源的 sig + client_id
            assert media["data"]["client_id"] == "c-fast", media["data"]
            assert media["data"]["sig"] == d.shim.workflow_signature(json.loads(body)), media["data"]
            req = None
            deadline = time.monotonic() + 2.0
            while req is None and time.monotonic() < deadline:
                events = [json.loads(line) for line in open(log, encoding="utf-8") if line.strip()]
                req = next((e for e in events if e.get("msg") == "http.request"
                            and e["data"].get("path") == "/prompt"), None)
                if req is None:
                    time.sleep(0.05)
            assert req is not None, "POST /prompt 的 http.request 必须落在同一份日志里"
            assert req["data"].get("sig") == media["data"]["sig"], (req["data"], media["data"])
        finally:
            d.ev = real_ev
            if proxy is not None:
                proxy.shutdown()
                proxy.server_close()
            upstream.shutdown()
            upstream.server_close()


def test_media_stage_budget_is_shared_across_refs():
    """MEDIA_STAGE_TIMEOUT 是**整段**素材暂存的预算，不是每步各一份：第二张图卡住时也要在
    预算内收线（HEAD+上传 各算一份会叠到 90 s+，又把 gateway 的 60 s 结论甩在前面）。"""
    class SecondRefStalls(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt, *args):
            pass

        def do_HEAD(self):
            if self.server.uploads >= 1:          # 第一张已传完 → 这次卡在 HEAD
                time.sleep(30)
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def do_POST(self):
            length = int(self.headers.get("Content-Length") or 0)
            self.rfile.read(length)
            if self.path.split("?", 1)[0] == "/upload/image":
                self.server.uploads += 1
                payload = b'{"name":"a.png","subfolder":"","type":"input"}'
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

    with tempfile.TemporaryDirectory() as data:
        log = os.path.join(data, "events.jsonl")
        userdata = os.path.join(data, "userdata")
        os.makedirs(os.path.join(userdata, "input"))
        for name in ("a.png", "b.png"):
            with open(os.path.join(userdata, "input", name), "wb") as fh:
                fh.write(b"PNG-X")
        real_ev, real_timeout = d.ev, d.MEDIA_STAGE_TIMEOUT
        d.ev = d.shim.make_emitter(log, "design", "local.design.proxy")
        d.MEDIA_STAGE_TIMEOUT = 1.0
        upstream = ThreadingHTTPServer(("127.0.0.1", 0), SecondRefStalls)
        upstream.daemon_threads = True
        upstream.uploads = 0
        threading.Thread(target=upstream.serve_forever, daemon=True).start()
        proxy = None
        try:
            router = d.Router([("127.0.0.1", upstream.server_address[1])], data)
            proxy = d.DesignHTTPServer(("127.0.0.1", 0), router, userdata)
            threading.Thread(target=proxy.serve_forever, daemon=True).start()
            body = json.dumps({"client_id": "c-two", "prompt": {
                "1": {"class_type": "LoadImage", "inputs": {"image": "a.png"}},
                "2": {"class_type": "LoadImage", "inputs": {"image": "b.png"}}}}).encode()
            t0 = time.monotonic()
            status, _, raw = request(proxy.server_address[1], "POST", "/prompt", body,
                                     {"Content-Type": "application/json"})
            took = time.monotonic() - t0
            assert status == 504, (status, raw[:200])
            assert took < 2.0, f"预算必须整段共享，实测 {took:.2f}s"
            assert json.loads(raw)["error"]["type"] == "proxy_upstream_timeout"
            events = [json.loads(line) for line in open(log, encoding="utf-8") if line.strip()]
            failed = next(e for e in events if e.get("msg") == "prompt.media.failed")
            refs = failed["data"]["refs"]
            assert refs[0]["action"] == "uploaded", refs[0]
            assert "timeout" in refs[1].get("err", ""), refs[1]
            assert failed["data"]["uploaded"] == ["a.png"], failed["data"]
            assert upstream.uploads == 1, "预算用尽后不该继续传第二张"
        finally:
            d.ev, d.MEDIA_STAGE_TIMEOUT = real_ev, real_timeout
            if proxy is not None:
                proxy.shutdown()
                proxy.server_close()
            upstream.shutdown()
            upstream.server_close()


def test_static_extensions_are_cached_locally_after_first_fetch():
    """compile 期前端要经我们拉几十个 /extensions/*.js；这些文件对同一份远端安装不变，
    第二次必须直接从内存回，别再占用远端的时间窗（LOCAL_MODEL_PREPARATION_FAILED 的成因）。"""
    class StaticUpstream(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt, *args):
            pass

        def do_GET(self):
            path = self.path.split("?", 1)[0]
            self.server.paths.append(path)
            if path == "/extensions/kjnodes/js/appearance.js":
                body = b"console.log('appearance');" * 8
                self.send_response(200)
                self.send_header("Content-Type", "text/javascript")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")     # 远端说别缓存也照样由我们缓存
                self.end_headers()
                self.wfile.write(body)
            elif path == "/scripts/app.js":
                body = b"export const app = 1;" * 4
                self.send_response(200)
                self.send_header("Content-Type", "text/javascript")
                self.send_header("Content-Encoding", "gzip")      # 带编码 → 不缓存（回放给没要 gzip 的客户端是错的）
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            elif path == "/api/features":
                body = b'{"features":[]}'
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            elif path.startswith("/api/global_subgraphs/"):
                body = b'{"nodes":[],"definitions":{"subgraphs":[]}}'
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            else:
                self.send_response(404)
                self.send_header("Content-Length", "0")
                self.end_headers()

    with tempfile.TemporaryDirectory() as data:
        log = os.path.join(data, "events.jsonl")
        userdata = os.path.join(data, "userdata")
        os.makedirs(userdata)
        real_ev = d.ev
        d.ev = d.shim.make_emitter(log, "design", "local.design.proxy")
        upstream = ThreadingHTTPServer(("127.0.0.1", 0), StaticUpstream)
        upstream.daemon_threads = True
        upstream.paths = []
        threading.Thread(target=upstream.serve_forever, daemon=True).start()
        proxy = None
        try:
            router = d.Router([("127.0.0.1", upstream.server_address[1])], data)
            proxy = d.DesignHTTPServer(("127.0.0.1", 0), router, userdata)
            threading.Thread(target=proxy.serve_forever, daemon=True).start()
            port = proxy.server_address[1]

            first = request(port, "GET", "/extensions/kjnodes/js/appearance.js")
            second = request(port, "GET", "/extensions/kjnodes/js/appearance.js")
            assert first[0] == second[0] == 200
            assert first[2] == second[2] == b"console.log('appearance');" * 8
            assert second[1]["Content-Type"] == "text/javascript"
            assert int(second[1]["Content-Length"]) == len(first[2])
            assert upstream.paths.count("/extensions/kjnodes/js/appearance.js") == 1, \
                f"第二次不该再打远端：{upstream.paths}"

            # 带 Content-Encoding 的静态件不进缓存：每次都要真取
            request(port, "GET", "/scripts/app.js")
            request(port, "GET", "/scripts/app.js")
            assert upstream.paths.count("/scripts/app.js") == 2, upstream.paths

            # /api/* 依赖远端状态，永远不缓存
            request(port, "GET", "/api/features")
            request(port, "GET", "/api/features")
            assert upstream.paths.count("/api/features") == 2, upstream.paths

            # 内容寻址的 subgraph（URL 里就是 sha256）：一次 compile 要拉上百个，必须命中
            hash_path = ("/api/global_subgraphs/" + "a" * 64)
            request(port, "GET", hash_path)
            request(port, "GET", hash_path)
            assert upstream.paths.count(hash_path) == 1, upstream.paths
            # 不带哈希的列表接口不是内容寻址，别缓存
            request(port, "GET", "/api/global_subgraphs")
            request(port, "GET", "/api/global_subgraphs")
            assert upstream.paths.count("/api/global_subgraphs") == 2, upstream.paths

            assert proxy.static_cache.hits >= 1 and proxy.static_cache.stores >= 1
            events = [json.loads(line) for line in open(log, encoding="utf-8") if line.strip()]
            cache_rows = [e for e in events if e.get("msg") == "http.request"
                          and (e["data"] or {}).get("path") == "/extensions/kjnodes/js/appearance.js"]
            assert [r["data"].get("cache") for r in cache_rows] == ["miss", "hit"], cache_rows
            assert any(e.get("msg") == "static.cache" for e in events), \
                [e.get("msg") for e in events][-12:]
        finally:
            d.ev = real_ev
            if proxy is not None:
                proxy.shutdown()
                proxy.server_close()
            upstream.shutdown()
            upstream.server_close()


def test_static_cache_evicts_by_ttl_and_size():
    """缓存自己会过期、会按字节上限 LRU 淘汰；超单件上限的（大产物）从不进内存。"""
    cache = d.StaticCache(ttl=10.0, max_item=8, max_bytes=16, max_entries=4)
    assert d.StaticCache.cacheable("GET", "/extensions/a.js")
    assert d.StaticCache.cacheable("GET", "/scripts/app.js")
    # 内容寻址：64 位 sha256 才算，短 hash / 列表接口都不缓存
    assert d.StaticCache.cacheable("GET", "/global_subgraphs/" + "b" * 64)
    for path in ("/api/features", "/extensions/a.js?v=1", "/view", "/system_stats",
                 "/global_subgraphs", "/global_subgraphs/" + "b" * 8,
                 "/global_subgraphs/not-a-hash-but-long-enough-xx"):
        assert not d.StaticCache.cacheable("GET", path), path
    assert not d.StaticCache.cacheable("POST", "/extensions/a.js")

    cache.put((0, "/extensions/a.js"), [("Content-Type", "text/javascript")], b"aaaa", now=100.0)
    assert cache.get((0, "/extensions/a.js"), now=105.0) is not None
    assert cache.get((0, "/extensions/a.js"), now=111.0) is None, "过 TTL 必须重取"
    assert cache.evictions == 1 and cache.bytes == 0

    cache.put((0, "/extensions/a.js"), [], b"aaaa", now=200.0)
    cache.put((0, "/extensions/b.js"), [], b"bbbb", now=200.0)
    cache.put((0, "/extensions/c.js"), [], b"cccc", now=200.0)
    cache.put((0, "/extensions/d.js"), [], b"dddd", now=200.0)
    assert cache.bytes == 16 and cache.evictions == 1, (cache.bytes, cache.evictions)
    cache.put((0, "/extensions/e.js"), [], b"eeee", now=200.0)     # 超出 16 字节上限 → 挤掉最老的 a
    assert cache.get((0, "/extensions/a.js"), now=201.0) is None
    assert cache.get((0, "/extensions/e.js"), now=201.0) is not None
    assert cache.bytes <= 16

    cache.put((0, "/extensions/big.js"), [], b"x" * 9, now=300.0)
    assert cache.get((0, "/extensions/big.js"), now=301.0) is None, "超过单件上限不缓存"


if __name__ == "__main__":
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for fn in fns:
        fn()
        print(f"✅ {fn.__name__}")
    print(f"\n{len(fns)} 项通过（MiniMax Design L1）")
