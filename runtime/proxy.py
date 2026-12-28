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
    python3 proxy.py                          # 默认 127.0.0.1:8188 -> 10.203.3.52:8000
    python3 proxy.py --listen 8188 --target 10.203.3.52:8001
    python3 proxy.py --multi                  # 8188/8189/8190 -> 远程 8000/8001/8002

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

DEFAULT_TARGETS = ["10.203.3.52:8000", "10.203.3.52:8001", "10.203.3.52:8002"]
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


def pump(src: socket.socket, dst: socket.socket, bucket: list) -> None:
    try:
        while True:
            data = src.recv(BUFFER)
            if not data:
                break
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
    t1 = threading.Thread(target=pump, args=(client, upstream, up), daemon=True)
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


def serve(listen_host: str, listen_port: int, target_host: str, target_port: int) -> None:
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
        threading.Thread(
            target=handle, args=(client, (target_host, target_port), label), daemon=True
        ).start()


def heartbeat(interval: float = 60.0) -> None:
    started = time.time()
    while True:
        time.sleep(interval)
        ev("heartbeat", dict(STATS, uptime_s=round(time.time() - started, 1)))


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--listen", default="127.0.0.1:8188", help="本机监听 host:port")
    ap.add_argument("--target", default="10.203.3.52:8000", help="远程 ComfyUI host:port")
    ap.add_argument(
        "--multi",
        action="store_true",
        help=f"同时映射 {DEFAULT_LISTEN_PORTS} -> {DEFAULT_TARGETS}",
    )
    args = ap.parse_args()

    lh, lp = parse_addr(args.listen)
    if lp == 0:
        lp = 8188

    pairs: list[tuple[int, str, int]] = []
    if args.multi:
        pairs = list(zip(DEFAULT_LISTEN_PORTS, (t.split(":")[0] for t in DEFAULT_TARGETS), (int(t.rsplit(":", 1)[1]) for t in DEFAULT_TARGETS)))
    else:
        th, tp = parse_addr(args.target)
        if tp == 0:
            tp = 8000
        pairs = [(lp, th, tp)]

    ev("start", {"pid": os.getpid(),
                 "pairs": [f"{p}->{th}:{tp}" for p, th, tp in pairs]})
    threading.Thread(target=heartbeat, daemon=True).start()
    for port, th, tp in pairs[1:]:
        threading.Thread(target=serve, args=(lh, port, th, tp), daemon=True).start()
    try:
        serve(lh, pairs[0][0], pairs[0][1], pairs[0][2])
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
