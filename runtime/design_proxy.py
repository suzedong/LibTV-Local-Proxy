#!/usr/bin/env python3
"""MiniMax Design L1：把 LAN ComfyUI 伪装成插件托管的 18188 后端。

只做三件事：
  1. HTTP/WebSocket 透传；仅改写 GET /system_stats（含 /api 前缀）的 system.argv；
  2. 预置 backend/current.json、.ready 与 backend-state.json，避免下载后端；
  3. 按 client_id / prompt_id / 上传文件名维持上游实例亲和。

不转换 workflow、不归一化 history、不接管 Design 云 API。

Design 画布上的「本机 H3 i2v」（L2：派生图、featured installs 映射、桌面预检占位）已下线；
本文件只留 cleanup_legacy_h3_i2v()，用于把旧机器上的那批遗留物幂等清掉。
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import http.client
import json
import os
import platform
import re
import signal
import socket
import struct
import sys
import tempfile
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import shim  # noqa: E402

MARKER = "libtv-local-proxy"
BACKUP_SUFFIX = ".libtv-proxy-backup"
DEFAULT_DATA_DIR = (os.environ.get("HUB_PLUGIN_DATA_DIR")
                    or os.path.expanduser("~/.hub/plugin-data/comfyui"))
DEFAULT_PLUGIN_DIR = "/Applications/MiniMax Design.app/Contents/Resources/bundled-plugins/comfyui"
DEFAULT_UPSTREAMS = ["10.203.3.52:8000", "10.203.3.52:8001", "10.203.3.52:8002"]
DEFAULT_PORT = 18188
# 已下线的 L2（Design 画布本机 H3 i2v）在旧机器上留下的痕迹。
# 这些值只用于一次性清理，不再参与任何派生；新机器上应当完全不存在。
LEGACY_H3_WORKFLOW_ID = "template:bWluaW1heF9oM19iZjE2X2kydg"
LEGACY_H3_WORKFLOW_FILENAME = "design-h3-i2v-remote.json"
LEGACY_H3_PREFLIGHT_DIRNAME = "h3-preflight-models"
LEGACY_H3_PREFLIGHT_MARKER = "libtv-h3-preflight-v1"
LOG_PATH = os.path.join(DEFAULT_DATA_DIR, "design-proxy.jsonl")
ev = shim.make_emitter(LOG_PATH, "design", "local.design.proxy")

HOP_HEADERS = {
    "connection", "keep-alive", "proxy-authenticate", "proxy-authorization",
    "te", "trailer", "trailers", "transfer-encoding", "upgrade", "host",
    "content-length", "accept-encoding", "date", "server",
}
CORS_HEADERS = {
    "access-control-allow-origin", "access-control-allow-credentials",
    "access-control-allow-methods", "access-control-allow-headers",
    "access-control-expose-headers", "access-control-max-age",
    "access-control-allow-private-network", "vary",
}


class DesignError(RuntimeError):
    pass


def atomic_json(path: str, value: dict) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".design-state-", dir=os.path.dirname(path))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(value, fh, ensure_ascii=False, indent=2)
            fh.write("\n")
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    finally:
        try:
            os.unlink(tmp)
        except OSError:
            pass


def read_json(path: str) -> dict:
    with open(path, encoding="utf-8") as fh:
        value = json.load(fh)
    if not isinstance(value, dict):
        raise ValueError(f"{path} 不是 JSON object")
    return value


def default_target() -> str:
    if sys.platform == "darwin":
        return "darwin-arm64" if platform.machine().lower() in ("arm64", "aarch64") else "darwin-x64"
    if sys.platform == "win32":
        raise DesignError("Windows 请用 --bundle-target 显式指定 CUDA 目标")
    raise DesignError(f"不支持的平台 {sys.platform}，请用 --bundle-target 指定")


def bundle_identity(plugin_dir: str, target: str) -> dict:
    manifest = read_json(os.path.join(plugin_dir, "hub", "backend-bundle.json"))
    info = (manifest.get("targets") or {}).get(target)
    if not isinstance(info, dict) or not isinstance(info.get("bundle"), dict):
        raise DesignError(f"backend-bundle.json 没有可用 target {target}")
    bundle = info["bundle"]
    for key in ("version", "buildId"):
        if not bundle.get(key):
            raise DesignError(f"bundle 缺 {key}")
    return bundle


def backend_directory(version: str, build_id: str, target: str) -> str:
    identity = f"{version}\0{build_id}\0{target}".encode("utf-8")
    digest = hashlib.sha256(identity).digest()[:4]
    return "b" + base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")


def resolve_install_root(data_dir: str, install_dir: str = "") -> str:
    return os.path.abspath(os.path.expanduser(install_dir or data_dir))


def prepare_state(data_dir: str, install_dir: str, plugin_dir: str, target: str) -> dict:
    """伪造 B5 安装态；只在 current.json 不存在时创建，不覆盖真实后端。"""
    data_dir = os.path.abspath(os.path.expanduser(data_dir))
    root = resolve_install_root(data_dir, install_dir)
    bundle = bundle_identity(plugin_dir, target)
    version, build_id = str(bundle["version"]), str(bundle["buildId"])
    directory = backend_directory(version, build_id, target)
    backend_root = os.path.join(root, "backend")
    version_dir = os.path.join(backend_root, directory)
    current_path = os.path.join(backend_root, "current.json")
    ready_path = os.path.join(version_dir, ".ready")
    created = False

    if os.path.isfile(current_path):
        current = read_json(current_path)
        actual = (str(current.get("version")), str(current.get("target", "legacy")),
                  str(current.get("buildId", "legacy")))
        if actual != (version, target, build_id):
            raise DesignError(
                f"已有安装态与当前 bundle 不一致：current={actual}，"
                f"bundle={(version, target, build_id)}；拒绝覆盖 {current_path}")
        directory = str(current.get("directory") or directory)
        ready_path = os.path.join(backend_root, directory, ".ready")
        if not os.path.isfile(ready_path) and current.get("managedBy") != MARKER:
            raise DesignError(f"真实安装缺 {ready_path}；拒绝把残缺安装伪造成 alreadyInstalled")
    else:
        if os.path.isdir(version_dir) and os.listdir(version_dir):
            raise DesignError(f"{version_dir} 非空但没有 current.json；可能是未完成安装，拒绝接管")
        created = True

    os.makedirs(os.path.join(root, "userdata"), exist_ok=True)
    for sub in ("custom_nodes", "models", "input", "output", "temp", "user"):
        os.makedirs(os.path.join(root, "userdata", sub), exist_ok=True)
    os.makedirs(os.path.dirname(ready_path), exist_ok=True)
    if not os.path.isfile(ready_path):
        with open(ready_path, "w", encoding="utf-8") as fh:
            fh.write(str(time.time()) + "\n")
    if created:
        atomic_json(current_path, {
            "version": version,
            "target": target,
            "buildId": build_id,
            "directory": directory,
            "launchArgs": bundle.get("launchArgs") or [],
            "managedBy": MARKER,
        })
    return {"dataDir": data_dir, "installDir": root, "userdata": os.path.join(root, "userdata"),
            "currentPath": current_path, "readyPath": ready_path,
            "backendStatePath": os.path.join(data_dir, "backend-state.json"),
            "version": version, "target": target, "buildId": build_id,
            "directory": directory, "created": created}


def write_backend_state(info: dict, pid: int, port: int) -> None:
    path = info["backendStatePath"]
    if os.path.isfile(path):
        try:
            previous = read_json(path)
        except (OSError, ValueError):
            previous = {}
        if previous.get("managedBy") != MARKER:
            backup = path + BACKUP_SUFFIX
            if not os.path.exists(backup):
                try:
                    with open(path, "rb") as src, open(backup, "wb") as dst:
                        dst.write(src.read())
                    os.chmod(backup, 0o600)
                except OSError as exc:
                    raise DesignError(f"备份原 backend-state 失败：{exc}") from exc
    atomic_json(path, {
        "pid": pid, "port": port, "version": info["version"], "target": info["target"],
        "buildId": info["buildId"], "installDir": info["installDir"],
        "backendDirectory": info["directory"], "startedAt": time.time(),
        "managedBy": MARKER,
    })


def restore_backend_state(data_dir: str) -> str:
    path = os.path.join(os.path.abspath(os.path.expanduser(data_dir)), "backend-state.json")
    try:
        state = read_json(path)
    except FileNotFoundError:
        return "absent"
    except (OSError, ValueError):
        return "invalid-left-untouched"
    if state.get("managedBy") != MARKER:
        return "untouched"
    backup = path + BACKUP_SUFFIX
    if os.path.isfile(backup):
        os.replace(backup, path)
        return "restored-backup"
    try:
        os.unlink(path)
    except FileNotFoundError:
        pass
    return "removed"


def purge_prepared_state(data_dir: str, install_dir: str = "") -> dict:
    """只删本实现创建的 current/.ready；绝不删除 userdata 或真实安装。"""
    data_dir = os.path.abspath(os.path.expanduser(data_dir))
    root = resolve_install_root(data_dir, install_dir)
    current_path = os.path.join(root, "backend", "current.json")
    try:
        current = read_json(current_path)
    except (OSError, ValueError) as exc:
        return {"current": "missing-or-invalid", "detail": str(exc)}
    if current.get("managedBy") != MARKER:
        return {"current": "not-created-by-proxy", "path": current_path}
    directory = str(current.get("directory") or current.get("version") or "")
    ready = os.path.join(root, "backend", directory, ".ready")
    removed = []
    for path in (current_path, ready):
        try:
            os.unlink(path)
            removed.append(path)
        except FileNotFoundError:
            pass
    version_dir = os.path.dirname(ready)
    try:
        os.rmdir(version_dir)
        removed.append(version_dir)
    except OSError:
        pass
    return {"removed": removed, "userdataKept": os.path.join(root, "userdata")}


def _legacy_workflow_local_id() -> str:
    """旧派生工作流的 local id 算法：user: + base64url(文件名)。"""
    raw = LEGACY_H3_WORKFLOW_FILENAME.encode("utf-8")
    return "user:" + base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _file_sha256(path: str) -> str:
    digest = hashlib.sha256()
    try:
        with open(path, "rb") as fh:
            for block in iter(lambda: fh.read(1 << 20), b""):
                digest.update(block)
    except OSError:
        return ""
    return digest.hexdigest()


def _legacy_preflight_marker(path: str) -> str | None:
    """只读 safetensors header；读不出结构或没有 metadata 就返回 None（= 不是我们的占位）。"""
    try:
        with open(path, "rb") as fh:
            length_raw = fh.read(8)
            if len(length_raw) != 8:
                return None
            header_len = struct.unpack("<Q", length_raw)[0]
            if header_len > 1024 * 1024:
                return None
            header = json.loads(fh.read(header_len))
    except (OSError, ValueError, struct.error):
        return None
    metadata = header.get("__metadata__") if isinstance(header, dict) else None
    if not isinstance(metadata, dict):
        return None
    return metadata.get("libtv_h3_preflight")


def _legacy_preflight_scan(root: str) -> tuple[list[str], list[str]]:
    """返回 (带我方 marker 的占位, 其余文件)；真实权重（含同名文件）只在后者里。"""
    ours, others = [], []
    for base, _dirs, names in os.walk(root):
        for name in names:
            path = os.path.join(base, name)
            if _legacy_preflight_marker(path) == LEGACY_H3_PREFLIGHT_MARKER:
                ours.append(path)
            else:
                others.append(path)
    return sorted(ours), sorted(others)


def cleanup_legacy_h3_i2v(data_dir: str, apply: bool) -> dict:
    """一次性清掉已下线的 Design H3 L2 遗留；幂等，只删能证明是我方的文件。

    三条判定（任一不满足 → 保留并在 kept 里说明原因）：
      1. installs：键必须等于旧 template id，且 local_workflow_id 等于旧派生值；
      2. 派生工作流：sha256 必须等于 installs 记录的 graph_sha256（用户改过就留）；
      3. 预检占位：safetensors header 的 __metadata__.libtv_h3_preflight 必须是旧 marker。
    model-paths.json 只摘掉自有目录；activeDirectory 仍指着它时不摘、也不删占位，
    避免把 Design 的模型根留成空目录。
    """
    data_root = os.path.abspath(os.path.expanduser(data_dir))
    workflow_path = os.path.join(data_root, "userdata", "user", "default", "workflows",
                                 LEGACY_H3_WORKFLOW_FILENAME)
    installs_path = os.path.join(data_root, "featured-workflow-installs.json")
    model_paths_path = os.path.join(data_root, "model-paths.json")
    preflight_root = os.path.join(data_root, LEGACY_H3_PREFLIGHT_DIRNAME)

    result = {
        "dataDir": data_root, "workflowPath": workflow_path, "installsPath": installs_path,
        "preflightRoot": preflight_root, "modelPathsPath": model_paths_path,
        "installsEntryRemoved": False, "workflowRemoved": False,
        "modelPathsDirectoryRemoved": False, "wouldRemove": [], "removedFiles": [],
        "kept": [], "changed": False, "applied": False,
    }

    installs, owned, registered = {}, False, None
    if os.path.isfile(installs_path):
        try:
            installs = read_json(installs_path)
        except (OSError, ValueError) as exc:
            result["kept"].append(f"installs 不可读，未改动：{exc}")
            installs = {}
    entry = installs.get(LEGACY_H3_WORKFLOW_ID)
    owned = isinstance(entry, dict) and entry.get("local_workflow_id") == _legacy_workflow_local_id()
    if entry is not None and not owned:
        result["kept"].append(f"installs[{LEGACY_H3_WORKFLOW_ID}] 不指向旧派生工作流，未改动")
    if owned:
        registered = entry.get("graph_sha256")

    workflow_ours = False
    if os.path.isfile(workflow_path):
        workflow_ours = bool(registered) and _file_sha256(workflow_path) == registered
        if not workflow_ours:
            result["kept"].append(f"{workflow_path} 与旧映射不符或无法归属，保留")

    preflight_files, preflight_others = ([], [])
    if os.path.isdir(preflight_root):
        preflight_files, preflight_others = _legacy_preflight_scan(preflight_root)
    result["wouldRemove"] = list(preflight_files)
    result["preflightKept"] = preflight_others
    config, remove_directory = None, False
    if os.path.isfile(model_paths_path):
        try:
            config = read_json(model_paths_path)
        except (OSError, ValueError) as exc:
            result["kept"].append(f"model-paths.json 不可读，未改动：{exc}")
            config = None
        if config is not None and (config.get("schemaVersion") != 1
                                   or not isinstance(config.get("directories"), list)):
            result["kept"].append("model-paths.json 不是受支持的 schemaVersion=1/directories，未改动")
            config = None
        if config is not None and preflight_root in config["directories"]:
            if config.get("activeDirectory") == preflight_root:
                result["kept"].append("activeDirectory 仍指向预检目录：先在 Design 设置里改回"
                                      "真实模型目录，再跑一次清理")
                result["kept"].extend(preflight_files)
                preflight_files, result["wouldRemove"] = [], []
            else:
                remove_directory = True

    result["changed"] = bool(owned or workflow_ours or remove_directory or preflight_files)
    if not apply or not result["changed"]:
        return result

    if owned:
        installs.pop(LEGACY_H3_WORKFLOW_ID, None)
        atomic_json(installs_path, installs)
        result["installsEntryRemoved"] = True
    if workflow_ours:
        try:
            os.unlink(workflow_path)
            result["workflowRemoved"] = True
        except FileNotFoundError:
            pass
    if remove_directory:
        config["directories"] = [item for item in config["directories"] if item != preflight_root]
        atomic_json(model_paths_path, config)
        result["modelPathsDirectoryRemoved"] = True
    removed = []
    for target in preflight_files:
        try:
            os.unlink(target)
            removed.append(target)
        except FileNotFoundError:
            pass
    if removed:
        for base, _dirs, names in os.walk(preflight_root, topdown=False):
            if not names:
                try:
                    os.rmdir(base)
                except OSError:
                    pass
    result["removedFiles"] = removed
    result["applied"] = True
    return result


def rewrite_system_stats(body: bytes, userdata: str, port: int) -> bytes:
    data = json.loads(body)
    system = data.setdefault("system", {})
    argv = list(system.get("argv") or [])
    value = os.path.abspath(userdata)
    for flag in ("--base-directory", "--port"):
        if flag in argv:
            index = argv.index(flag)
            if index + 1 < len(argv):
                argv[index + 1] = value if flag == "--base-directory" else str(port)
            else:
                argv.append(value if flag == "--base-directory" else str(port))
        elif flag == "--base-directory":
            argv.extend([flag, value])
        else:
            argv.extend([flag, str(port)])
    system["argv"] = argv
    return json.dumps(data, ensure_ascii=False).encode("utf-8")


def parse_addr(value: str) -> tuple[str, int]:
    host, _, port = value.rpartition(":")
    if not host or not port:
        raise DesignError(f"上游必须是 host:port：{value}")
    return host, int(port)


class Router:
    """client/prompt/file 到固定上游的内存映射；重启后不保证旧任务亲和。"""

    def __init__(self, upstreams: list[tuple[str, int]]):
        if not upstreams:
            raise DesignError("至少需要一个上游")
        self.upstreams = upstreams
        self.lock = threading.RLock()
        self.clients: dict[str, int] = {}
        self.prompts: dict[str, int] = {}
        self.files: dict[tuple[str, str, str], int] = {}
        self.names: dict[str, int] = {}
        self.rr = 0
        self.last: int | None = None

    def _next(self) -> int:
        index = self.rr % len(self.upstreams)
        self.rr += 1
        self.last = index
        return index

    @staticmethod
    def _client(query: dict, body=None) -> str:
        for key in ("clientId", "client_id"):
            value = query.get(key)
            if value and value[0]:
                return value[0]
        if isinstance(body, dict) and isinstance(body.get("client_id"), str):
            return body["client_id"]
        return ""

    @staticmethod
    def _prompt_id(path: str, query: dict) -> str:
        match = re.match(r"^/history/([^/]+)", path)
        if match:
            return urllib.parse.unquote(match.group(1))
        for key in ("prompt_id", "promptId"):
            if query.get(key) and query[key][0]:
                return query[key][0]
        return ""

    def _file_index(self, path: str, query: dict) -> int | None:
        if path != "/view" or not query.get("filename"):
            return None
        name = query["filename"][0]
        subfolder = (query.get("subfolder") or [""])[0]
        kind = (query.get("type") or [""])[0]
        return self.files.get((kind, subfolder, name), self.names.get(name))

    def choose(self, method: str, path: str, query: dict, request_json=None) -> int:
        client = self._client(query, request_json)
        prompt_id = self._prompt_id(path, query)
        file_idx = self._file_index(path, query)
        with self.lock:
            if prompt_id and prompt_id in self.prompts:
                return self.prompts[prompt_id]
            if file_idx is not None:
                return file_idx
            if client and client in self.clients:
                return self.clients[client]
            if method == "POST" and path == "/prompt":
                candidates = set()
                if isinstance(request_json, dict):
                    raw = json.dumps(request_json.get("prompt") or {}, ensure_ascii=False)
                    candidates = {idx for name, idx in self.names.items() if name and name in raw}
                if client and client in self.clients:
                    idx = self.clients[client]
                elif len(candidates) == 1:
                    idx = next(iter(candidates))
                else:
                    idx = self._next()
                if client:
                    self.clients[client] = idx
                self.last = idx
                return idx
            if len(self.clients) == 1:
                return next(iter(self.clients.values()))
            return self.last if self.last is not None else 0

    def choose_ws(self, client: str) -> int:
        with self.lock:
            if client in self.clients:
                return self.clients[client]
            idx = self._next()
            if client:
                self.clients[client] = idx
            return idx

    def remember(self, method: str, path: str, query: dict, request_json, status: int, body: bytes) -> None:
        if status != 200 or not body:
            return
        try:
            data = json.loads(body)
        except (ValueError, UnicodeDecodeError):
            return
        with self.lock:
            client = self._client(query, request_json)
            if method == "POST" and path == "/prompt" and isinstance(data, dict):
                prompt_id = data.get("prompt_id")
                if isinstance(prompt_id, str):
                    idx = self.clients.get(client, self.last)
                    if idx is not None:
                        self.prompts[prompt_id] = idx
            elif method == "POST" and path.startswith("/upload/") and isinstance(data, dict):
                name = data.get("name")
                if isinstance(name, str):
                    idx = self.clients.get(client, self.last if self.last is not None else 0)
                    self._remember_file(data.get("type") or "", data.get("subfolder") or "", name, idx)
            elif method == "GET" and path.startswith("/history") and isinstance(data, dict):
                idx = self.choose(method, path, query)
                prompt_id = self._prompt_id(path, query)
                if prompt_id:
                    self.prompts[prompt_id] = idx
                for history_id, entry in data.items():
                    if isinstance(history_id, str) and isinstance(entry, dict):
                        self.prompts[history_id] = idx
                        self._learn_files(entry.get("outputs"), idx)

    def _remember_file(self, kind, subfolder, name, idx: int) -> None:
        if not isinstance(kind, str) or not isinstance(subfolder, str) or not isinstance(name, str):
            return
        self.files[(kind, subfolder, name)] = idx
        self.names[name] = idx
        if "/" in name:
            self.names[name.rsplit("/", 1)[-1]] = idx

    def _learn_files(self, value, idx: int) -> None:
        if isinstance(value, dict):
            name = value.get("filename")
            if isinstance(name, str):
                self._remember_file(value.get("type") or "output",
                                    value.get("subfolder") or "", name, idx)
            for child in value.values():
                self._learn_files(child, idx)
        elif isinstance(value, list):
            for child in value:
                self._learn_files(child, idx)


class DesignHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address, router: Router, userdata: str):
        self.router = router
        self.userdata = userdata
        super().__init__(address, Handler)


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server: DesignHTTPServer

    def log_message(self, fmt, *args):
        pass

    def _body(self) -> bytes:
        length = int(self.headers.get("Content-Length") or 0)
        return self.rfile.read(length) if length else b""

    def _headers(self) -> dict:
        return {k: v for k, v in self.headers.items()
                if k.lower() not in HOP_HEADERS and k.lower() != "sec-fetch-site"}

    def _cors(self) -> None:
        origin = self.headers.get("Origin")
        self.send_header("Access-Control-Allow-Origin", origin or "*")
        if origin:
            self.send_header("Vary", "Origin")
            self.send_header("Access-Control-Allow-Credentials", "true")
        if self.headers.get("Access-Control-Request-Private-Network"):
            self.send_header("Access-Control-Allow-Private-Network", "true")

    def _options(self) -> None:
        self.send_response(204)
        self._cors()
        self.send_header("Access-Control-Allow-Methods", "GET, HEAD, POST, PUT, DELETE, PATCH, OPTIONS")
        requested = self.headers.get("Access-Control-Request-Headers")
        self.send_header("Access-Control-Allow-Headers", requested or "*")
        self.send_header("Access-Control-Expose-Headers", "*")
        self.send_header("Access-Control-Max-Age", "600")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _upstream(self, idx: int):
        host, port = self.server.router.upstreams[idx]
        conn = http.client.HTTPConnection(host, port, timeout=300)
        return conn, (host, port)

    def _send_response(self, resp, data: bytes | None) -> None:
        self.send_response(resp.status, resp.reason)
        for key, value in resp.getheaders():
            lower = key.lower()
            if lower in HOP_HEADERS or lower in CORS_HEADERS:
                continue
            self.send_header(key, value)
        self._cors()
        length = resp.getheader("Content-Length")
        chunked = False
        if data is not None:
            length = str(len(data))
        if length is not None:
            self.send_header("Content-Length", length)
        elif self.command != "HEAD" and resp.status not in (204, 304):
            self.send_header("Transfer-Encoding", "chunked")
            chunked = True
        self.end_headers()
        if self.command == "HEAD" or resp.status in (204, 304):
            return
        if data is not None:
            self.wfile.write(data)
            return
        while True:
            block = resp.read(65536)
            if not block:
                break
            if chunked:
                self.wfile.write(f"{len(block):X}\r\n".encode("ascii") + block + b"\r\n")
            else:
                self.wfile.write(block)
        if chunked:
            self.wfile.write(b"0\r\n\r\n")

    def _handle(self) -> None:
        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path
        route_path = "/" if path == "/api" else path[4:] if path.startswith("/api/") else path
        query = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)
        body = self._body()
        if self.command == "OPTIONS":
            self._options()
            return
        request_json = None
        content_type = (self.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
        if content_type == "application/json" and body:
            try:
                request_json = json.loads(body)
            except ValueError:
                request_json = None
        idx = self.server.router.choose(self.command, route_path, query, request_json)
        buffer_response = (
            (self.command == "GET" and route_path == "/system_stats")
            or (self.command == "POST" and route_path in ("/prompt", "/upload/image"))
            or (self.command == "GET" and route_path.startswith("/history"))
        )
        conn = None
        try:
            conn, upstream = self._upstream(idx)
            conn.request(self.command, self.path, body=body or None, headers=self._headers())
            resp = conn.getresponse()
            data = resp.read() if buffer_response else None
            if data is not None and resp.status == 200 and self.command == "GET" and route_path == "/system_stats":
                try:
                    data = rewrite_system_stats(data, self.server.userdata, self.server.server_address[1])
                except (ValueError, OSError) as exc:
                    ev("system_stats.rewrite_failed", {"err": str(exc)}, "warn")
            if data is not None:
                self.server.router.remember(self.command, route_path, query, request_json, resp.status, data)
            self._send_response(resp, data)
            event = {"method": self.command, "path": path or "/",
                     "status": resp.status, "upstream": f"{upstream[0]}:{upstream[1]}"}
            if resp.status >= 400:
                event.update({
                    "origin": self.headers.get("Origin", ""),
                    "referer": self.headers.get("Referer", ""),
                    "userAgent": self.headers.get("User-Agent", ""),
                    "secFetchSite": self.headers.get("Sec-Fetch-Site", ""),
                })
                if data:
                    event["responseBody"] = data[:500].decode("utf-8", "replace")
            ev("http.request", event, "warn" if resp.status >= 400 else "info")
        except (OSError, http.client.HTTPException) as exc:
            ev("upstream.error", {"path": path, "err": str(exc)}, "error")
            if not self.wfile.closed:
                try:
                    self.send_error(502)
                except OSError:
                    pass
            self.close_connection = True
        finally:
            if conn is not None:
                conn.close()

    do_GET = do_POST = do_PUT = do_DELETE = do_PATCH = do_HEAD = do_OPTIONS = _handle

    def handle_one_request(self):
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
            method = getattr(self, "do_" + self.command, None)
            if method is None:
                self.send_error(501)
            else:
                method()
            self.wfile.flush()
        except TimeoutError:
            self.close_connection = True

    def _ws_tunnel(self) -> None:
        parsed = urllib.parse.urlsplit(self.path)
        query = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)
        client = Router._client(query)
        idx = self.server.router.choose_ws(client)
        host, port = self.server.router.upstreams[idx]
        try:
            upstream = socket.create_connection((host, port), timeout=15)
        except OSError as exc:
            ev("ws.connect_failed", {"err": str(exc)}, "error")
            self.send_error(502)
            return
        upstream.settimeout(None)
        lines = [f"{self.command} {self.path} HTTP/1.1", f"Host: {host}:{port}"]
        for key, value in self.headers.items():
            lower = key.lower()
            if lower in ("host", "content-length", "accept-encoding", "sec-fetch-site"):
                continue
            if lower == "connection":
                value = "Upgrade"
            lines.append(f"{key}: {value}")
        upstream.sendall(("\r\n".join(lines) + "\r\n\r\n").encode("iso-8859-1"))
        buf = b""
        while b"\r\n\r\n" not in buf:
            block = upstream.recv(4096)
            if not block:
                self.send_error(502)
                upstream.close()
                return
            buf += block
        head, rest = buf.split(b"\r\n\r\n", 1)
        self.wfile.write(head + b"\r\n\r\n")
        self.wfile.flush()
        if rest:
            self.connection.sendall(rest)
        ev("ws.open", {"client": client, "upstream": f"{host}:{port}"})

        def pump(src, dst):
            try:
                while True:
                    block = src.recv(65536)
                    if not block:
                        break
                    dst.sendall(block)
            except OSError:
                pass
            finally:
                try:
                    dst.shutdown(socket.SHUT_WR)
                except OSError:
                    pass

        first = threading.Thread(target=pump, args=(self.connection, upstream), daemon=True)
        second = threading.Thread(target=pump, args=(upstream, self.connection), daemon=True)
        first.start()
        second.start()
        first.join()
        second.join()
        upstream.close()
        ev("ws.closed", {"client": client, "upstream": f"{host}:{port}"})


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("command", nargs="?", default="serve",
                    choices=("serve", "prepare-state", "restore-state", "purge-state"))
    ap.add_argument("--data-dir", default=os.environ.get("HUB_PLUGIN_DATA_DIR") or DEFAULT_DATA_DIR)
    ap.add_argument("--install-dir", default="")
    ap.add_argument("--plugin-dir", default=DEFAULT_PLUGIN_DIR)
    ap.add_argument("--bundle-target", default="")
    ap.add_argument("--port", type=int, default=DEFAULT_PORT)
    ap.add_argument("--upstream", action="append", default=[], help="host:port，可重复；默认三台 4090")
    args = ap.parse_args()
    target = args.bundle_target or default_target()

    if args.command == "restore-state":
        print(json.dumps({"result": restore_backend_state(args.data_dir)}, ensure_ascii=False))
        return 0
    if args.command == "purge-state":
        result = restore_backend_state(args.data_dir)
        print(json.dumps({"restore": result,
                          "purge": purge_prepared_state(args.data_dir, args.install_dir)},
                         ensure_ascii=False, indent=2))
        return 0

    info = prepare_state(args.data_dir, args.install_dir, args.plugin_dir, target)
    if args.command == "prepare-state":
        print(json.dumps(info, ensure_ascii=False, indent=2))
        return 0

    os.makedirs(args.data_dir, exist_ok=True)
    global LOG_PATH, ev
    LOG_PATH = os.path.join(args.data_dir, "design-proxy.jsonl")
    ev = shim.make_emitter(LOG_PATH, "design", "local.design.proxy")
    upstreams = [parse_addr(value) for value in (args.upstream or DEFAULT_UPSTREAMS)]
    router = Router(upstreams)
    server = DesignHTTPServer(("127.0.0.1", args.port), router, info["userdata"])
    write_backend_state(info, os.getpid(), args.port)
    ev("start", {"pid": os.getpid(), "port": args.port,
                 "upstreams": [f"{h}:{p}" for h, p in upstreams],
                 "installDir": info["installDir"], "userdata": info["userdata"]})
    print(f"MiniMax Design 伪装后端：http://127.0.0.1:{args.port} -> "
          + ", ".join(f"{h}:{p}" for h, p in upstreams), flush=True)

    def stop(signum, frame):
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, stop)
    try:
        server.serve_forever(poll_interval=0.5)
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        result = restore_backend_state(args.data_dir)
        ev("stop", {"pid": os.getpid(), "state": result})
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except DesignError as exc:
        print(f"❌ {exc}", file=sys.stderr)
        sys.exit(1)
    except OSError as exc:
        print(f"❌ {exc}", file=sys.stderr)
        sys.exit(1)
