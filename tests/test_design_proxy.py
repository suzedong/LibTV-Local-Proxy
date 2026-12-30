"""MiniMax Design L1：安装态、亲和与 HTTP/WS 透传的本地回归。

不依赖远端 4090，也不读写 ~/.hub。直接运行：python3 tests/test_design_proxy.py
"""
from __future__ import annotations

import http.client
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import types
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
        route_path = os.path.join(state_dir, "router-routes.json")
        assert os.path.isfile(route_path)
        assert os.stat(route_path).st_mode & 0o777 == 0o600

        restored = d.Router(upstreams, state_dir)
        assert restored.clients == {"c-a": 0, "c-b": 1}
        assert restored.prompts["p1"] == 1
        assert restored.choose("GET", "/history/p1", query) == 1
        view_query = {"filename": ["out-b.png"], "subfolder": [""], "type": ["output"]}
        assert restored.choose("GET", "/view", view_query) == 1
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
        status, _, raw = request(proxy_port, "GET", "/api/view?filename=out.png&type=output")
        assert status == 200 and raw == b"PNG-DATA"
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


if __name__ == "__main__":
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for fn in fns:
        fn()
        print(f"✅ {fn.__name__}")
    print(f"\n{len(fns)} 项通过（MiniMax Design L1）")
