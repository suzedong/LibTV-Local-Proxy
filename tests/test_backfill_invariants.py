#!/usr/bin/env python3
"""契约回归：产物回写的不变量（LibTV-DESIGN.md §3.7，§9 缺口 2）。

主进程只认「命名空间目录里恰好 1 个本地普通文件」，并要求 nlink==1、权限收紧。
回写实现因此必须：临时文件落在 outputs **之外**再 rename 进去、chmod 0600、
按 (subfolder, filename) 去重、失败不留半成品。这里逐条钉住。

跑法：python3 test_backfill_invariants.py
"""
from __future__ import annotations

import json
import os
import socket
import stat
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

# 测试事件绝不能进生产日志（explain 会把它们当生产证据）；必须在 import shim 之前设
os.environ.setdefault("H3_LOG_DIR", os.path.join(os.environ.get("TMPDIR", "/tmp"), "h3_test_logs"))
# 亲和表也一样：绝不能把测试路由写进受管 local-h3（真 shim 重启后会当回事）
os.environ.setdefault("H3_ROUTE_FILE",
                      os.path.join(os.environ.get("TMPDIR", "/tmp"), "h3_test_routes.json"))
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "runtime"))
import shim

BLOB = b"\x00\x00\x00 ftypisom" + b"z" * 4096
TMP_PREFIX = ".h3-artifact-"


def history(subfolder: str, filename: str, completed: bool = True) -> bytes:
    entry = {"outputs": {"92": {"images": [{"filename": filename,
                                            "subfolder": subfolder, "type": "output"}]}},
             "status": {"status_str": "success", "completed": completed}}
    if not completed:
        entry["status"]["status_str"] = "error"
    return json.dumps({"pid-1": entry}).encode()


class _Server:
    """假上游：按 /view 查询串决定返回内容，并统计被请求次数。"""

    def __init__(self, status: int = 200, blob: bytes = BLOB):
        self.hits, self.queries, self.status, self.blob = 0, [], status, blob
        self.truncate = False
        outer = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                outer.hits += 1
                outer.queries.append(self.path)
                if outer.status != 200:
                    self.send_response(outer.status)
                    self.end_headers()
                    return
                self.send_response(200)
                self.send_header("Content-Length", str(len(outer.blob)))
                self.end_headers()
                payload = outer.blob[:100] if outer.truncate else outer.blob
                self.wfile.write(payload)
                self.wfile.flush()
                if outer.truncate:
                    self.close_connection = True

        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.port = self.srv.server_address[1]
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def close(self):
        self.srv.shutdown()
        self.srv.server_close()


class _Case:
    """临时受管目录 + 打补丁的 shim 全局，退出即还原。"""

    def __init__(self, server: _Server):
        self.server = server
        self.root = tempfile.mkdtemp(prefix="h3-backfill-")
        self.outputs = os.path.join(self.root, "outputs")
        os.makedirs(self.outputs, mode=0o700)
        self.saved = (shim.OUTPUTS_DIR, shim.BACKFILLED, shim.UPSTREAM_HOST,
                      shim.UPSTREAM_PORT, shim.tempfile.mkstemp, shim.ROUTE_FILE,
                      list(shim.EXTRA_UPSTREAMS))
        shim.OUTPUTS_DIR = self.outputs
        shim.BACKFILLED = set()
        shim.UPSTREAM_HOST, shim.UPSTREAM_PORT = "127.0.0.1", server.port
        shim.ROUTE_FILE = os.path.join(self.root, "shim-routes.json")
        shim.EXTRA_UPSTREAMS = []
        self.mkstemp_dirs = []
        real = tempfile.mkstemp

        def spy(*a, **k):
            self.mkstemp_dirs.append(k.get("dir") or (a[2] if len(a) > 2 else None))
            return real(*a, **k)

        class _TF:
            mkstemp = staticmethod(spy)
        shim.tempfile = _TF()
        self._real_tempfile = tempfile

    def run(self, data: bytes):
        shim._backfill_outputs(data)

    def close(self):
        shim.tempfile = self._real_tempfile
        shim.OUTPUTS_DIR, shim.BACKFILLED, shim.UPSTREAM_HOST, shim.UPSTREAM_PORT = self.saved[:4]
        shim.ROUTE_FILE, shim.EXTRA_UPSTREAMS = self.saved[5], list(self.saved[6])
        for dirpath, _dirs, files in os.walk(self.root):
            for f in files:
                os.unlink(os.path.join(dirpath, f))
        os.rmdir(self.outputs) if not os.listdir(self.outputs) else None


def _files_under(d: str):
    out = []
    for dirpath, _dirs, files in os.walk(d):
        for f in files:
            out.append(os.path.join(dirpath, f))
    return out


def with_case(fn, status: int = 200, blob: bytes = BLOB):
    srv = _Server(status, blob)
    case = _Case(srv)
    try:
        fn(case)
    finally:
        case.close()
        srv.close()
    return case


def test_written_file_is_private_regular_single_link():
    def check(c: _Case):
        c.run(history("ns-9", "h3_v.mp4"))
        t = os.path.join(c.outputs, "ns-9", "h3_v.mp4")
        assert os.path.isfile(t)
        st = os.stat(t)
        assert stat.S_ISREG(st.st_mode) and not stat.S_ISLNK(st.st_mode)
        assert stat.S_IMODE(st.st_mode) == 0o600, oct(stat.S_IMODE(st.st_mode))
        assert st.st_nlink == 1, "硬链接会被主进程判为不可信产物"
        assert open(t, "rb").read() == BLOB
    with_case(check)


def test_namespace_dir_holds_exactly_one_file():
    def check(c: _Case):
        c.run(history("ns-9", "h3_v.mp4"))
        c.run(history("ns-7", "h3_v2.mp4"))
        assert sorted(os.listdir(c.outputs)) == ["ns-7", "ns-9"]
        for d in ("ns-7", "ns-9"):
            assert len(os.listdir(os.path.join(c.outputs, d))) == 1, os.listdir(os.path.join(c.outputs, d))
    with_case(check)


def test_temp_file_never_lands_inside_outputs():
    def check(c: _Case):
        c.run(history("ns-9", "h3_v.mp4"))
        assert c.mkstemp_dirs and all(d == c.root for d in c.mkstemp_dirs), c.mkstemp_dirs
        assert not [p for p in _files_under(c.outputs) if os.path.basename(p).startswith(TMP_PREFIX)]
        assert not [p for p in _files_under(c.root) if os.path.basename(p).startswith(TMP_PREFIX)]
    with_case(check)


def test_idempotent_no_refetch_no_dup():
    def check(c: _Case):
        data = history("ns-9", "h3_v.mp4")
        c.run(data)
        hits_after_first, files_after_first = c.server.hits, len(_files_under(c.outputs))
        c.run(data)
        assert files_after_first == 1
        assert len(_files_under(c.outputs)) == 1, "重复落盘/多出一份产物"
        assert c.server.hits == hits_after_first, "已回写还重复拉流"
    with_case(check)


def test_existing_local_file_is_not_refetched():
    def check(c: _Case):
        d = os.path.join(c.outputs, "ns-9")
        os.makedirs(d, mode=0o700)
        with open(os.path.join(d, "h3_v.mp4"), "wb") as fh:
            fh.write(b"local")
        before = c.server.hits
        c.run(history("ns-9", "h3_v.mp4"))
        assert c.server.hits == before, "本地已有还去上游拉"
        assert open(os.path.join(d, "h3_v.mp4"), "rb").read() == b"local", "不得覆盖既有产物"
    with_case(check)


def test_failed_fetch_leaves_no_partial_file():
    def check(c: _Case):
        c.run(history("ns-9", "h3_v.mp4"))
        assert not os.path.exists(os.path.join(c.outputs, "ns-9", "h3_v.mp4"))
        assert _files_under(c.root) == [], _files_under(c.root)
    srv = _Server(status=404)
    c = _Case(srv)
    try:
        check(c)
    finally:
        c.close()
        srv.close()


def test_truncated_download_is_discarded_and_retried():
    srv = _Server()
    srv.truncate = True
    c = _Case(srv)
    try:
        data = history("ns-9", "h3_v.mp4")
        c.run(data)
        target = os.path.join(c.outputs, "ns-9", "h3_v.mp4")
        assert not os.path.exists(target), "截断的响应不能被当成完整产物 replace"
        assert _files_under(c.root) == [], _files_under(c.root)
        assert ("ns-9", "h3_v.mp4") not in shim.BACKFILLED

        srv.truncate = False
        c.run(data)
        assert open(target, "rb").read() == BLOB
        assert srv.hits == 2, "失败不能污染 BACKFILLED，下一轮必须能重试"
        assert not [p for p in _files_under(c.root)
                    if os.path.basename(p).startswith(TMP_PREFIX)]
    finally:
        c.close()
        srv.close()


def test_download_reads_bounded_chunks_and_fsyncs():
    reads, fsync_calls = [], []
    real_connection = shim.http.client.HTTPConnection
    real_fsync = os.fsync

    class FakeResponse:
        status = 200

        def __init__(self):
            self.pos = 0

        def getheader(self, name):
            return str(len(BLOB)) if name.lower() == "content-length" else None

        def read(self, amt):
            reads.append(amt)
            if self.pos >= len(BLOB):
                return b""
            chunk = BLOB[self.pos:self.pos + 1024]
            self.pos += len(chunk)
            return chunk

    class FakeConnection:
        def __init__(self, *_args, **_kwargs):
            self.resp = FakeResponse()

        def request(self, *_args, **_kwargs):
            pass

        def getresponse(self):
            return self.resp

        def close(self):
            pass

    def fsync_spy(fd):
        fsync_calls.append(fd)
        return real_fsync(fd)

    shim.http.client.HTTPConnection = FakeConnection
    shim.os.fsync = fsync_spy
    try:
        def check(c: _Case):
            c.run(history("ns-9", "h3_v.mp4"))
            assert open(os.path.join(c.outputs, "ns-9", "h3_v.mp4"), "rb").read() == BLOB
        with_case(check)
    finally:
        shim.http.client.HTTPConnection = real_connection
        shim.os.fsync = real_fsync
    assert reads and all(n == shim.VIEW_CHUNK for n in reads), reads
    assert len(fsync_calls) == 1, "落盘后、replace 前必须 fsync 临时文件"


def test_concurrent_backfill_fetches_only_once():
    def check(c: _Case):
        data = history("ns-9", "h3_v.mp4")
        barrier = threading.Barrier(8)
        errors = []

        def worker():
            try:
                barrier.wait(timeout=5)
                c.run(data)
            except BaseException as exc:
                errors.append(exc)

        threads = [threading.Thread(target=worker) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(30)
        assert not any(t.is_alive() for t in threads)
        assert not errors, errors
        assert c.server.hits == 1, f"同命名空间并发回写必须复用首个成品：{c.server.hits}"
        assert os.listdir(os.path.join(c.outputs, "ns-9")) == ["h3_v.mp4"]
        assert not [p for p in _files_under(c.root)
                    if os.path.basename(p).startswith(TMP_PREFIX)]
    with_case(check)


def test_incomplete_status_is_not_backfilled():
    def check(c: _Case):
        c.run(history("ns-9", "h3_v.mp4", completed=False))
        assert _files_under(c.outputs) == []
    with_case(check)


def test_empty_subfolder_writes_at_outputs_root():
    def check(c: _Case):
        c.run(history("", "h3_v.mp4"))
        assert os.path.isfile(os.path.join(c.outputs, "h3_v.mp4"))
        assert os.listdir(c.outputs) == ["h3_v.mp4"]
    with_case(check)


def test_dedup_key_includes_subfolder():
    def check(c: _Case):
        c.run(history("ns-a", "same.mp4"))
        c.run(history("ns-b", "same.mp4"))
        assert os.path.isfile(os.path.join(c.outputs, "ns-a", "same.mp4"))
        assert os.path.isfile(os.path.join(c.outputs, "ns-b", "same.mp4"))
    with_case(check)


if __name__ == "__main__":
    fns = [(k, v) for k, v in sorted(globals().items()) if k.startswith("test_")]
    for name, fn in fns:
        fn()
        print(f"✅ {name}")
    print(f"\n{len(fns)} 项通过（产物回写不变量）")
