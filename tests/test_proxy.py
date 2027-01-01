"""通路 2 裸转发器：公网口 Host 重写与首包缓冲的本地回归。

不依赖远端 4090。直接运行：python3 tests/test_proxy.py
"""
from __future__ import annotations

import os
import socket
import sys
import tempfile
import threading

os.environ.setdefault("H3_LOG_DIR", os.path.join(tempfile.gettempdir(), "h3_test_logs"))
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "runtime"))
import proxy  # noqa: E402


def test_rewrite_request_swaps_host_and_forces_close():
    raw = (b"GET /system_stats HTTP/1.1\r\nHost: 127.0.0.1:8188\r\n"
           b"Connection: keep-alive\r\n\r\n")
    out = proxy.rewrite_request(raw, "121.17.49.99", 8000)
    assert b"Host: 121.17.49.99:8000\r\n" in out
    assert b"Connection: close\r\n" in out
    assert b"127.0.0.1" not in out


def test_rewrite_request_keeps_websocket_upgrade_alive():
    raw = (b"GET /ws HTTP/1.1\r\nHost: 127.0.0.1:8188\r\nConnection: Upgrade\r\n"
           b"Upgrade: websocket\r\n\r\n")
    out = proxy.rewrite_request(raw, "121.17.49.99", 8000)
    assert b"Host: 121.17.49.99:8000\r\n" in out
    assert b"Connection: Upgrade\r\n" in out
    assert b"Connection: close" not in out


def test_rewrite_request_adds_missing_host_and_preserves_body():
    raw = b"POST /upload/image HTTP/1.1\r\nContent-Length: 5\r\n\r\nhello"
    out = proxy.rewrite_request(raw, "121.17.49.99", 8000)
    head, body = out.split(b"\r\n\r\n", 1)
    lines = head.split(b"\r\n")
    assert b"Host: 121.17.49.99:8000" in lines
    assert b"Connection: close" in lines
    assert body == b"hello"


def test_pump_rewrites_only_the_first_header_block():
    client_a, client_b = socket.socketpair()
    up_a, up_b = socket.socketpair()
    bucket = [0]
    t = threading.Thread(
        target=proxy.pump,
        args=(client_a, up_a, bucket, ("121.17.49.99", 8000)),
        daemon=True,
    )
    t.start()
    try:
        client_b.sendall(b"GET /queue HTTP/1.1\r\nHost: 127.0.0.1:8188\r\n\r\n")
        first = up_b.recv(4096)
        assert b"Host: 121.17.49.99:8000" in first
        client_b.sendall(b"tail-bytes")
        assert up_b.recv(4096) == b"tail-bytes"
        client_b.close()
        t.join(timeout=2)
        assert not t.is_alive()
    finally:
        for sock in (client_a, client_b, up_a, up_b):
            sock.close()


def test_pump_without_target_passes_through():
    a1, a2 = socket.socketpair()
    b1, b2 = socket.socketpair()
    bucket = [0]
    t = threading.Thread(target=proxy.pump, args=(a1, b1, bucket), daemon=True)
    t.start()
    try:
        raw = b"HTTP/1.1 200 OK\r\nHost: keep\r\n\r\nbody"
        a2.sendall(raw)
        assert b2.recv(4096) == raw
        a2.close()
        t.join(timeout=2)
        assert bucket[0] == len(raw)
    finally:
        for sock in (a1, a2, b1, b2):
            sock.close()


if __name__ == "__main__":
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for fn in fns:
        fn()
        print(f"✅ {fn.__name__}")
    print(f"\n{len(fns)} 项通过（通路 2 转发器）")
