#!/usr/bin/env python3
"""LibTV Local Proxy — 把远程 ComfyUI 伪装成本机 ComfyUI。

comfy-cli（LibTV 的 comfyui@public 插件捆绑引擎）解析 "local" 目标有两条路径：

  1. jobs / run / logs 等：--host/--port 参数 > config.ini 的 background 键
     > 默认 127.0.0.1:8188
  2. models 系列（list-folders / list-folder / search / show）：
     resolve_target() 硬编码回落 127.0.0.1:8188，不读 background

因此在本机 127.0.0.1:8188 起一个纯 TCP 转发器指向远程实例，
comfy-mcp 的全部 35 个工具（HTTP + WebSocket 都走 TCP）就会把远程当本机。

用法:
    python3 proxy.py                          # 默认 127.0.0.1:8188 -> 档案里的 8000
    python3 proxy.py --listen 8188 --target 10.203.3.52:8001
    python3 proxy.py --multi                  # 8188/8189/8190 -> 档案里的 8000/8001/8002

上游地址默认取内外网档案（local-h3/upstream-profile.json，`ctl upstream` 写；局域网口 /
公网口是同一批实例）—— 三条线读同一份档案，才不会切完出现半刀切的上游。显式 --target 才覆盖。

无需 SSH（远程已绑 0.0.0.0 且可达）；如需走 SSH 隧道，等价命令:
    ssh -N -L 8188:127.0.0.1:8000 <user>@10.203.3.52
"""

from __future__ import annotations

import argparse
import os
import shutil
import socket
import sys
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import shim  # noqa: E402  事件格式的唯一事实源（不能让 shim/proxy 各写一套）

DEFAULT_LISTEN_PORTS = [8188, 8189, 8190]
BUFFER = 65536
LOG_PATH = os.path.join(shim.LOG_DIR, "h3-proxy.log")
ev = shim.make_emitter(LOG_PATH, "proxy", "local.h3.proxy")
STATS = {"connections": 0, "bytes_to_upstream": 0, "bytes_to_client": 0,
         "upstream_errors": 0, "listening": []}


def parse_addr(value: str, default_host: str = "127.0.0.1") -> tuple[str, int]:
    if ":" in value:
        host, _, port = value.rpartition(":")
        return (host or default_host, int(port))
    return (value, 0)  # port 0 -> filled by caller mapping


def rewrite_request(data: bytes, target_host: str, target_port: int) -> bytes:
    """把请求头里的 Host 换成目标实例；公网口只认自己的 host。

    实测公网口 121.17.49.99 对 `Host: 127.0.0.1:8188` 直接复位连接（局域网口不挑，
    两个口是同一台机器），裸转发器原样透传 Host 在 wan 档案下会把 8188/8189/8190
    全打死。非 WebSocket 请求补 `Connection: close`：pump 只重写首包，keep-alive
    复用的后续请求会带着原始 Host 出去。WebSocket 升级请求保持长连。
    """
    marker = b"\r\n\r\n"
    if marker not in data:
        return data
    head, rest = data.split(marker, 1)
    lines = head.split(b"\r\n")
    host_value = f"{target_host}:{target_port}".encode()
    is_websocket = any(
        line.lower().startswith(b"upgrade:") and b"websocket" in line.lower()
        for line in lines[1:]
    )
    replaced_host = False
    replaced_connection = False
    for i, line in enumerate(lines):
        lower = line.lower()
        if lower.startswith(b"host:"):
            lines[i] = b"Host: " + host_value
            replaced_host = True
        elif not is_websocket and lower.startswith(b"connection:"):
            lines[i] = b"Connection: close"
            replaced_connection = True
    if not replaced_host:
        lines.insert(1, b"Host: " + host_value)
    if not is_websocket and not replaced_connection:
        lines.insert(2, b"Connection: close")
    return b"\r\n".join(lines) + marker + rest


def pump(src: socket.socket, dst: socket.socket, bucket: list,
         rewrite_target: tuple[str, int] | None = None) -> None:
    pending = b""
    headers_done = rewrite_target is None
    try:
        while True:
            data = src.recv(BUFFER)
            if not data:
                break
            if not headers_done:
                pending += data
                if b"\r\n\r\n" not in pending and len(pending) < 262144:
                    continue
                if b"\r\n\r\n" in pending:
                    data = rewrite_request(pending, rewrite_target[0], rewrite_target[1])
                else:
                    data = pending
                pending = b""
                headers_done = True
            dst.sendall(data)
            bucket[0] += len(data)
    except OSError:
        pass
    finally:
        try:
            dst.shutdown(socket.SHUT_WR)
        except OSError:
            pass


def handle(client: socket.socket, target: tuple[str, int], label: str) -> None:
    try:
        upstream = socket.create_connection(target, timeout=10)
    except OSError as exc:
        STATS["upstream_errors"] += 1
        ev("upstream.unreachable", {"label": label, "err": str(exc)}, "error")
        client.close()
        return
    STATS["connections"] += 1
    started = time.time()
    up, down = [0], [0]
    t1 = threading.Thread(target=pump, args=(client, upstream, up, (target[0], target[1])), daemon=True)
    t2 = threading.Thread(target=pump, args=(upstream, client, down), daemon=True)
    t1.start()
    t2.start()
    t1.join()
    t2.join()
    client.close()
    upstream.close()
    STATS["bytes_to_upstream"] += up[0]
    STATS["bytes_to_client"] += down[0]
    ev("connection.closed", {"label": label, "up_bytes": up[0], "down_bytes": down[0],
                             "seconds": round(time.time() - started, 3)})


def serve(listen_host: str, listen_port: int, target_host: str, target_port: int,
          resolve=None) -> None:
    label = f"{listen_port}->{target_host}:{target_port}"
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind((listen_host, listen_port))
    srv.listen(64)
    STATS["listening"].append(listen_port)
    print(f"[{label}] listening on {listen_host}:{listen_port}  事件流: {LOG_PATH}", flush=True)
    ev("listen", {"label": label, "host": listen_host, "port": listen_port,
                  "upstream": f"{target_host}:{target_port}"})
    while True:
        client, _ = srv.accept()
        # 双链路自动：每条连接按实例端口重算当前可达链路（shim.resolve_cluster 有 TTL 缓存），
        # VPN 断连/恢复都不必重启 proxy 或手切档案。
        target = resolve() if resolve else (target_host, target_port)
        tag = f"{listen_port}->{target[0]}:{target[1]}"
        threading.Thread(
            target=handle, args=(client, target, tag), daemon=True
        ).start()


def heartbeat(interval: float = 60.0) -> None:
    started = time.time()
    while True:
        time.sleep(interval)
        ev("heartbeat", dict(STATS, uptime_s=round(time.time() - started, 1)))


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--listen", default="127.0.0.1:8188", help="本机监听 host:port")
    ap.add_argument("--target", default="", help="远程 ComfyUI host:port（默认取内外网档案）")
    ap.add_argument(
        "--multi",
        action="store_true",
        help=f"同时映射 {DEFAULT_LISTEN_PORTS} -> 档案里的集群（缺档案 = 局域网 8000/8001/8002）",
    )
    args = ap.parse_args()

    lh, lp = parse_addr(args.listen)
    if lp == 0:
        lp = 8188

    profile = ""
    pairs: list[tuple[int, str, int]] = []
    resolvers: dict[int, object] = {}
    if args.multi:
        profile = "auto"
        cluster = shim.resolve_cluster()
        pairs = [(lp_, h, p) for lp_, (h, p) in zip(DEFAULT_LISTEN_PORTS, cluster)]
        if len(pairs) != len(DEFAULT_LISTEN_PORTS):      # 半套监听 = comfy-cli 的 models 族随机失败
            ev("upstream_profile.error", {"profile": profile,
                                          "cluster": [f"{h}:{p}" for h, p in cluster],
                                          "need": DEFAULT_LISTEN_PORTS}, "error")
        # 8188/8189/8190 分别对应 8000/8001/8002，运行期按实例端口自动在两条链路间回退
        for listen_port, _, target_port in pairs:
            resolvers[listen_port] = (lambda p=target_port:
                                      next((u for u in shim.resolve_cluster() if u[1] == p),
                                           (pairs[0][1], p)))
    else:
        th, tp = parse_addr(args.target) if args.target else ("", 0)
        if tp == 0:
            profile, cluster = shim.upstream_cluster()
            th, tp = cluster[0]
        pairs = [(lp, th, tp)]

    ev("start", {"pid": os.getpid(), "profile": profile or "explicit",
                 "pairs": [f"{p}->{th}:{tp}" for p, th, tp in pairs]})
    threading.Thread(target=heartbeat, daemon=True).start()
    for port, th, tp in pairs[1:]:
        threading.Thread(target=serve, args=(lh, port, th, tp, resolvers.get(port)),
                         daemon=True).start()
    try:
        serve(lh, pairs[0][0], pairs[0][1], pairs[0][2], resolvers.get(pairs[0][0]))
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
