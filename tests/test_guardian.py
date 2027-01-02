#!/usr/bin/env python3
"""
test_guardian.py — 模拟 LibTV 主进程侧，完整走一遍 Guardian 协议验证 shim.py：
  bootstrap -> attestation(HMAC 验签) -> challenge/proof -> 签名 GET /system_stats -> qu() 校验
  -> 签名 GET /history (上游真实数据) -> WS 升级隧道冒烟
所有校验逻辑复刻 app.asar 中的 hf/Qu/Qn/qu 函数（见 LibTV-RESEARCH.md §4.6）。
"""
import hashlib
import hmac
import json
import os
import secrets
import socket
import struct
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))

DF = b"libtv:h3:report-v1\0"
WU = b"libtv:h3:conn-v1\0"
KU = b"libtv:h3:req-v1\0"
FORK_ID = "comfy-v0.36.0-libtv-h3-v1"
UPSTREAM_VERSION = "0.36.0"
UF = ["fork_id", "generation", "instance", "model_paths_sha256", "nodes", "port", "upstream_version", "version"]
REQUIRED_NODES = ["BasicGuider", "BasicScheduler", "CLIPLoader", "ComfyMathExpression",
                  "ComfySwitchNode", "CreateVideo", "GetImageSize", "GetVideoComponents",
                  "ImageScaleToTotalPixels", "KSamplerSelect", "LoadAudio", "LoadImage",
                  "LoadVideo", "LoraLoaderModelOnly", "MiniMaxH3ImageToVideo",
                  "MiniMaxH3ReferenceToVideo", "PrimitiveBoolean", "PrimitiveFloat",
                  "PrimitiveInt", "PrimitiveStringMultiline", "RandomNoise",
                  "ResolutionSelector", "SamplerCustomAdvanced", "SaveVideo", "UNETLoader",
                  "VAEDecode", "VAEDecodeAudio", "VAELoader"]


def u32be(n): return struct.pack(">I", n)


def shim_upstream():
    """默认上游 = 当前实际可达的那条物理链路（两条入口自动回退），和三条线保持一致。"""
    runtime = os.path.join(HERE, "..", "runtime")
    if runtime not in sys.path:
        sys.path.insert(0, runtime)
    import shim
    return shim.resolve_cluster(force=True)[0]

def u64be(n): return struct.pack(">Q", n)
def u16be(n): return struct.pack(">H", n)


def hmac_bytes(key, parts):
    m = hmac.new(key, b"", hashlib.sha256)
    for p in parts:
        m.update(p)
    return m.digest()


def signed_headers(secret, gen, instance, method, path, ws=False):
    nonce = secrets.token_bytes(16)
    ts = int(time.time())
    mac = hmac_bytes(secret, [KU, u32be(gen), instance, u64be(ts), nonce,
                              u16be(len(method)), method.encode("ascii"),
                              u16be(len(path)), path.encode("ascii"),
                              bytes([1 if ws else 0])]).hex()
    return {
        "X-LibTV-H3-Version": "1",
        "X-LibTV-H3-Generation": str(gen),
        "X-LibTV-H3-Timestamp": str(ts),
        "X-LibTV-H3-Nonce": nonce.hex(),
        "X-LibTV-H3-Mac": mac,
    }


def http_request(port, method, path, headers=None, body=None):
    s = socket.create_connection(("127.0.0.1", port), timeout=20)
    req = f"{method} {path} HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nConnection: close\r\n"
    for k, v in (headers or {}).items():
        req += f"{k}: {v}\r\n"
    if body:
        req += f"Content-Length: {len(body)}\r\n"
    req += "\r\n"
    s.sendall(req.encode() + (body or b""))
    chunks = []
    while True:
        d = s.recv(65536)
        if not d:
            break
        chunks.append(d)
    s.close()
    raw = b"".join(chunks)
    head, _, payload = raw.partition(b"\r\n\r\n")
    lines = head.split(b"\r\n")
    status = int(lines[0].split(b" ")[1])
    headers = {}
    for ln in lines[1:]:
        k, _, v = ln.partition(b":")
        headers[k.strip().lower().decode()] = v.strip().decode()
    return status, headers, payload


def main():
    gen = 1
    instance = secrets.token_bytes(16)
    secret = secrets.token_bytes(32)

    # 真实父进程把报告控制通道挂在子进程 fd 3（stdio[3]），bootstrap 走 stdin
    rep_r, rep_w0 = os.pipe()
    os.dup2(rep_w0, 3)  # 保证子进程继承到的写端就是 fd 3
    log_dir = os.path.join(os.environ.get("TMPDIR", "/tmp"), "h3_test_logs")
    os.makedirs(log_dir, exist_ok=True)
    # 默认上游 = 当前可达链路（shim.resolve_cluster）：公网口关掉后偏好 wan 也只剩 LAN 可达，
    # 钉死任一条入口都会让 system_stats 全部超时 502；显式 H3_SHIM_UPSTREAM 仍可覆盖。
    up_host, up_port = shim_upstream()
    env = {k: v for k, v in os.environ.items() if not k.startswith("H3_SHIM_")}
    env.update(
        H3_SHIM_UPSTREAM=os.environ.get("H3_SHIM_UPSTREAM") or up_host,
        H3_SHIM_UPSTREAM_PORT=os.environ.get("H3_SHIM_UPSTREAM_PORT", str(up_port)),
        # 亲和表也不能进受管 local-h3：真 shim 重启后会把这些测试路由当回事
        H3_ROUTE_FILE=os.path.join(log_dir, "h3_test_routes.json"),
        H3_NODES_FILE=os.path.join(log_dir, "h3_test_nodes.json"),
        H3_LOG_DIR=log_dir)
    proc = subprocess.Popen(
        [sys.executable, os.path.join(HERE, "..", "runtime", "shim.py"), "--ignored-args"],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        pass_fds=(3,),
        env=env,
    )
    os.close(rep_w0)
    os.close(3)

    try:
        # 1. bootstrap
        proc.stdin.write(b"H3B1" + u32be(gen) + instance + secret)
        proc.stdin.flush()
        print("[test] bootstrap sent")

        # 2. attestation (复刻 hf) — 从 fd3 管道读，直到 EOF
        chunks = []
        while True:
            b = os.read(rep_r, 65536)
            if not b:
                break
            chunks.append(b)
        raw = b"".join(chunks)
        assert len(raw) >= 4, "empty report"
        hdr = raw[:4]
        (ln,) = struct.unpack(">I", hdr)
        assert 32 <= ln <= 65536, "attestation length invalid"
        # hf(): e.length === 4 + r，r 覆盖 payload+HMAC
        assert len(raw) == 4 + ln, f"report framing wrong: {len(raw)} != {4 + ln}"
        payload, mac = raw[4:-32], raw[-32:]
        expect = hmac_bytes(secret, [DF, payload])
        assert hmac.compare_digest(mac, expect), "attestation HMAC mismatch"
        att = json.loads(payload)
        assert sorted(att.keys()) == UF, f"keys not sorted: {list(att.keys())}"
        assert att["version"] == 1 and att["generation"] == gen
        assert att["instance"] == instance.hex()
        assert att["fork_id"] == FORK_ID and att["upstream_version"] == UPSTREAM_VERSION
        nodes = att["nodes"]
        assert nodes == sorted(nodes) and all(len(n.encode()) <= 256 for n in nodes)
        missing = [n for n in REQUIRED_NODES if n not in nodes]
        assert not missing, f"required nodes missing from attestation: {missing}"
        port = att["port"]
        assert 1 <= port <= 65535
        print(f"[test] attestation OK, port={port}, nodes={len(nodes)}")

        # 3. challenge (复刻 nf()+Qu())：body 必须为空，凭证在响应头
        nonce = secrets.token_bytes(16)
        status, hd, body = http_request(port, "GET", "/.libtv/h3/challenge",
                                        {"X-LibTV-H3-Challenge-Nonce": nonce.hex()})
        assert status == 200, f"challenge status {status}"
        assert len(body) == 0, f"challenge body must be empty, got {len(body)} bytes"
        assert hd.get("x-libtv-h3-version") == "1", f"challenge version hdr: {hd}"
        assert hd.get("x-libtv-h3-generation") == str(gen)
        assert hd.get("x-libtv-h3-instance") == instance.hex()
        proof = hmac_bytes(secret, [WU, u32be(gen), instance, nonce]).hex()
        assert hmac.compare_digest(hd.get("x-libtv-h3-proof", ""), proof), "challenge proof mismatch"
        print("[test] challenge/proof OK (empty body, header creds)")

        # 3b. keep-alive 同 socket 复用（nf() 把后续请求钉在 challenge 的 socket 上）
        ks = socket.create_connection(("127.0.0.1", port), timeout=20)
        n2 = secrets.token_bytes(16)
        ks.sendall(f"GET /.libtv/h3/challenge HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nX-LibTV-H3-Challenge-Nonce: {n2.hex()}\r\n\r\n".encode())
        buf = b""
        while b"\r\n\r\n" not in buf:
            d = ks.recv(4096)
            assert d, "keep-alive challenge closed connection"
            buf += d
        assert b"200" in buf.split(b"\r\n")[0]
        h2 = signed_headers(secret, gen, instance, "GET", "/system_stats")
        req2 = f"GET /system_stats HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n" + "".join(f"{k}: {v}\r\n" for k, v in h2.items()) + "\r\n"
        ks.sendall(req2.encode())
        buf2 = b""
        while True:
            try:
                d = ks.recv(65536)
            except socket.timeout:
                break
            if not d:
                break
            buf2 += d
            if b"\r\n\r\n" in buf2:
                # content-length 读满即止
                head2, _, rest = buf2.partition(b"\r\n\r\n")
                cl = int([l.split(b":")[1] for l in head2.split(b"\r\n") if l.lower().startswith(b"content-length")][0])
                if len(rest) >= cl:
                    break
        assert b"200" in buf2.split(b"\r\n")[0], f"keep-alive system_stats: {buf2[:80]!r}"
        assert b"devices" in buf2 and b"pytorch" in buf2
        ks.close()
        print("[test] keep-alive socket reuse OK")

        # 4. signed GET /system_stats + qu() 校验
        h = signed_headers(secret, gen, instance, "GET", "/system_stats")
        status, hd, body = http_request(port, "GET", "/system_stats", h)
        assert status == 200, f"system_stats status {status}"
        d = json.loads(body)
        sysd, devs = d.get("system") or {}, d.get("devices") or []
        assert sysd.get("os") == "win32", "os gate"
        assert sysd.get("embedded_python") is True, "embedded_python gate"
        assert sysd.get("pytorch_version") == "2.13.0+cu130", "torch gate"
        dev = devs[0]
        assert dev.get("type") == "cuda" and isinstance(dev.get("name"), str) and dev["name"].strip()
        assert isinstance(dev.get("vram_total"), (int, float)) and dev["vram_total"] > 0
        print("[test] /system_stats qu() gates OK:", dev["name"])

        # 5. signed GET /history -> 上游真实数据
        h = signed_headers(secret, gen, instance, "GET", "/history")
        status, hd, body = http_request(port, "GET", "/history", h)
        assert status == 200, f"history status {status}"
        hist = json.loads(body)
        print(f"[test] /history proxied OK ({len(hist)} entries from upstream)")

        # 5b. signed POST /prompt（无效图，验证 POST body 转发链路，不会执行）
        graph = json.dumps({"prompt": {"1": {"class_type": "NoSuchNode", "inputs": {}}}}).encode()
        h = signed_headers(secret, gen, instance, "POST", "/prompt")
        h["Content-Type"] = "application/json"
        status, hd, body = http_request(port, "POST", "/prompt", h, graph)
        assert status == 400 and b"NoSuchNode" in body, f"prompt forward unexpected: {status} {body[:120]}"
        print("[test] POST /prompt forwarded to upstream OK (validation error echoed)")

        # 6. WS 升级隧道冒烟
        s = socket.create_connection(("127.0.0.1", port), timeout=15)
        import base64
        key = base64.b64encode(secrets.token_bytes(16)).decode()
        h = signed_headers(secret, gen, instance, "GET", "/ws?test=1", ws=True)
        req = f"GET /ws?clientId=test HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n"
        for k, v in h.items():
            req += f"{k}: {v}\r\n"
        req += "\r\n"
        s.sendall(req.encode())
        resp = s.recv(4096)
        assert b"101" in resp.split(b"\r\n")[0], f"WS upgrade failed: {resp[:80]!r}"
        print("[test] WS tunnel upgrade OK")
        s.close()

        print("\n[test] ALL GUARDIAN PROTOCOL CHECKS PASSED")
        print(f"[test] 事件流：{os.path.join(log_dir, 'h3-shim.log')}")
    finally:
        proc.kill()
        proc.wait()


if __name__ == "__main__":
    main()
