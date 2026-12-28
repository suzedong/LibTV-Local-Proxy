"""MiniMax Design L1：安装态、亲和与 HTTP/WS 透传的本地回归。

不依赖远端 4090，也不读写 ~/.hub。直接运行：python3 tests/test_design_proxy.py
"""
from __future__ import annotations

import hashlib
import http.client
import json
import os
import socket
import struct
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

os.environ.setdefault("H3_LOG_DIR", os.path.join(tempfile.gettempdir(), "h3_test_logs"))
os.environ["HUB_PLUGIN_DATA_DIR"] = tempfile.mkdtemp(prefix="h3_design_test_data_")
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "runtime"))
import design_proxy as d  # noqa: E402

TARGET = "darwin-arm64"
VERSION = "0.1.15"
BUILD = "build-test-1"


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
            assert status == 200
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


def write_placeholder(path: str, marker: str | None) -> None:
    """与旧 preflight 占位同构的最小 safetensors：<u64 header 长度> + header + 4 字节数据。"""
    header = {"__metadata__": {}, "preflight_only": {
        "dtype": "F32", "shape": [1], "data_offsets": [0, 4]}}
    if marker:
        header["__metadata__"]["libtv_h3_preflight"] = marker
    raw = json.dumps(header, separators=(",", ":")).encode("utf-8")
    raw += b" " * (-len(raw) % 8)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as fh:
        fh.write(struct.pack("<Q", len(raw)) + raw + b"\0\0\0\0")


# 旧 L2 派生工作流的 local id 是 user: + base64url(文件名)，写死以证明与已发布的形态兼容
LEGACY_LOCAL_ID = "user:ZGVzaWduLWgzLWkydi1yZW1vdGUuanNvbg"


def make_legacy_h3_state(root: str) -> dict:
    """复刻一台「开过 L2」的机器：installs 映射、派生图、预检占位 + model-paths 注入。"""
    data = os.path.join(root, "data")
    workflow_path = os.path.join(data, "userdata", "user", "default", "workflows",
                                 d.LEGACY_H3_WORKFLOW_FILENAME)
    d.atomic_json(workflow_path, {"nodes": [{"id": 105, "widgets_values": ["p"] * 5}],
                                  "links": [], "definitions": {"subgraphs": []}})
    with open(workflow_path, "rb") as fh:
        digest = hashlib.sha256(fh.read()).hexdigest()
    other = {"local_workflow_id": "user:other", "metadata": {"id": "template:other"}}
    installs_path = os.path.join(data, "featured-workflow-installs.json")
    d.atomic_json(installs_path, {
        d.LEGACY_H3_WORKFLOW_ID: {"local_workflow_id": LEGACY_LOCAL_ID,
                                  "metadata": {"id": d.LEGACY_H3_WORKFLOW_ID},
                                  "graph_sha256": digest, "source_sha256": "bd893e8e"},
        "template:other": other,
    })
    models = os.path.join(data, "userdata", "models")
    os.makedirs(models, exist_ok=True)
    preflight_root = os.path.join(data, d.LEGACY_H3_PREFLIGHT_DIRNAME)
    ours = os.path.join(preflight_root, "vae", "minimax_h3_video_vae_fp16.safetensors")
    real = os.path.join(preflight_root, "vae", "user_real.safetensors")
    write_placeholder(ours, d.LEGACY_H3_PREFLIGHT_MARKER)
    with open(real, "wb") as fh:
        fh.write(b"real weights")
    model_paths_path = os.path.join(data, "model-paths.json")
    d.atomic_json(model_paths_path, {
        "schemaVersion": 1, "directories": [models, preflight_root],
        "activeDirectory": models, "managedDataDirectory": models,
    })
    return {"data": data, "workflowPath": workflow_path, "installsPath": installs_path,
            "modelPathsPath": model_paths_path, "models": models,
            "preflightRoot": preflight_root, "ours": ours, "real": real, "other": other}


def test_cleanup_removes_legacy_installs_workflow_and_preflight():
    with tempfile.TemporaryDirectory() as root:
        state = make_legacy_h3_state(root)

        plan = d.cleanup_legacy_h3_i2v(state["data"], apply=False)
        assert plan["changed"] is True and plan["applied"] is False
        assert plan["wouldRemove"] == [state["ours"]]
        assert d.LEGACY_H3_WORKFLOW_ID in d.read_json(state["installsPath"])
        assert os.path.isfile(state["workflowPath"]) and os.path.isfile(state["ours"])

        result = d.cleanup_legacy_h3_i2v(state["data"], apply=True)
        assert result["installsEntryRemoved"] is True
        assert result["workflowRemoved"] is True
        assert result["modelPathsDirectoryRemoved"] is True
        assert result["removedFiles"] == [state["ours"]]

        installs = d.read_json(state["installsPath"])
        assert d.LEGACY_H3_WORKFLOW_ID not in installs
        assert installs["template:other"] == state["other"]
        assert not os.path.exists(state["workflowPath"])
        assert not os.path.exists(state["ours"])
        with open(state["real"], "rb") as fh:
            assert fh.read() == b"real weights"
        assert result["preflightKept"] == [state["real"]]
        assert d.read_json(state["modelPathsPath"])["directories"] == [state["models"]]
        assert d.read_json(state["modelPathsPath"])["activeDirectory"] == state["models"]

        again = d.cleanup_legacy_h3_i2v(state["data"], apply=True)
        assert again["changed"] is False and again["applied"] is False


def test_cleanup_keeps_user_workflow_and_foreign_state():
    with tempfile.TemporaryDirectory() as root:
        data = os.path.join(root, "data")
        workflow_path = os.path.join(data, "userdata", "user", "default", "workflows",
                                     d.LEGACY_H3_WORKFLOW_FILENAME)
        d.atomic_json(workflow_path, {"nodes": [{"id": 1, "widgets_values": ["user edit"]}]})
        other = {"local_workflow_id": "user:other", "metadata": {"id": "template:other"}}
        installs_path = os.path.join(data, "featured-workflow-installs.json")
        d.atomic_json(installs_path, {"template:other": other})
        model_paths_path = os.path.join(data, "model-paths.json")
        config = {"schemaVersion": 2, "directories": [os.path.join(data, "models")]}
        d.atomic_json(model_paths_path, config)

        result = d.cleanup_legacy_h3_i2v(data, apply=True)
        assert result["changed"] is False and result["applied"] is False
        assert os.path.isfile(workflow_path)
        assert d.read_json(installs_path) == {"template:other": other}
        assert d.read_json(model_paths_path) == config
        assert any("无法归属" in note for note in result["kept"])


def test_cleanup_keeps_edited_workflow_but_drops_stale_mapping():
    with tempfile.TemporaryDirectory() as root:
        state = make_legacy_h3_state(root)
        with open(state["workflowPath"], "ab") as fh:
            fh.write(b" ")           # 用户动过 → sha 不再等于 installs 记录的 graph_sha256

        result = d.cleanup_legacy_h3_i2v(state["data"], apply=True)
        assert result["installsEntryRemoved"] is True
        assert result["workflowRemoved"] is False
        assert os.path.isfile(state["workflowPath"])
        assert d.LEGACY_H3_WORKFLOW_ID not in d.read_json(state["installsPath"])


def test_cleanup_leaves_preflight_alone_when_active_directory_points_at_it():
    with tempfile.TemporaryDirectory() as root:
        state = make_legacy_h3_state(root)
        config = d.read_json(state["modelPathsPath"])
        config["activeDirectory"] = state["preflightRoot"]
        d.atomic_json(state["modelPathsPath"], config)
        os.unlink(state["workflowPath"])          # 只留「模型根还指着预检目录」这一种状态

        result = d.cleanup_legacy_h3_i2v(state["data"], apply=True)
        assert result["installsEntryRemoved"] is True
        assert result["removedFiles"] == []
        assert os.path.isfile(state["ours"])
        assert d.read_json(state["modelPathsPath"])["directories"] == config["directories"]
        assert any("activeDirectory" in note for note in result["kept"])


if __name__ == "__main__":
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for fn in fns:
        fn()
        print(f"✅ {fn.__name__}")
    print(f"\n{len(fns)} 项通过（MiniMax Design L1）")
