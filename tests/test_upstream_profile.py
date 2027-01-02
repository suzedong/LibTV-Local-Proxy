"""上游集群：单一入口地址 + comfy-cli background 同步。

10.203.3.52 / 121.17.49.99 是同一批 4090 的两条物理链路入口，业务上不区分；公网口已在
路由器侧关闭，所以只连 shim.DEFAULT_CLUSTER 那一个入口。锁死四件事：
  1. 内置集群 = 单入口 × 三实例端口；env / sidecar 只能整体钉死，绝不产生半套集群；
  2. background 判据与 sync-background 挑当前可达实例，不钉死失联的 8000；
  3. background 键只换括号里的内容，畸形写法整行纠正；
  4. `ctl upstream` 只剩 status / sync-background：换入口地址改 shim.py，三条线一起跟上。
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import sys
import tempfile
from types import SimpleNamespace

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "runtime"))
sys.path.insert(0, ROOT)
import ctl  # noqa: E402
import shim  # noqa: E402

HOST = shim.UPSTREAM_HOST


def test_builtin_cluster_is_the_single_entry():
    assert shim.upstream_cluster() == [(HOST, p) for p in shim.DEFAULT_PORTS]
    assert [p for _, p in shim.upstream_cluster()] == [8000, 8001, 8002]


def test_env_override_pins_one_instance_whole():
    saved = (shim.UPSTREAM_CONFIG, shim.UPSTREAM_HOST, shim.UPSTREAM_PORT,
             shim.EXTRA_UPSTREAMS, shim.UPSTREAM_POLICY)
    os.environ["H3_SHIM_UPSTREAM"] = "192.168.9.9"
    os.environ["H3_SHIM_UPSTREAM_PORT"] = "8123"
    try:
        shim.UPSTREAM_CONFIG = "/nonexistent/shim-upstream.json"   # 别吃到真 sidecar
        shim._apply_upstream_config()
        assert shim.cluster() == [("192.168.9.9", 8123)], "env 钉死 = 只有主选，不产生半套集群"
        assert shim.UPSTREAM_POLICY == "fixed"
    finally:
        for k in ("H3_SHIM_UPSTREAM", "H3_SHIM_UPSTREAM_PORT"):
            os.environ.pop(k, None)
        (shim.UPSTREAM_CONFIG, shim.UPSTREAM_HOST, shim.UPSTREAM_PORT,
         shim.EXTRA_UPSTREAMS, shim.UPSTREAM_POLICY) = saved
        shim._apply_upstream_config()


def test_sidecar_pin_overrides_builtin():
    saved = (shim.UPSTREAM_CONFIG, shim.UPSTREAM_HOST, shim.UPSTREAM_PORT,
             shim.EXTRA_UPSTREAMS, shim.UPSTREAM_POLICY)
    with tempfile.TemporaryDirectory() as tmp:
        pin = os.path.join(tmp, "shim-upstream.json")
        with open(pin, "w", encoding="utf-8") as fh:
            json.dump({"host": "192.168.9.9", "port": 8123}, fh)
        shim.UPSTREAM_CONFIG = pin
        try:
            shim._apply_upstream_config()
            assert shim.cluster() == [("192.168.9.9", 8123)]
            assert shim.UPSTREAM_POLICY == "fixed"
        finally:
            (shim.UPSTREAM_CONFIG, shim.UPSTREAM_HOST, shim.UPSTREAM_PORT,
             shim.EXTRA_UPSTREAMS, shim.UPSTREAM_POLICY) = saved
            shim._apply_upstream_config()


def test_expected_background_avoids_down_instance():
    """background 不钉死失联的 8000：挑当前可达的实例，让 comfy-cli 继续可用。"""
    old = ctl.port_open
    ctl.port_open = lambda port, host="127.0.0.1", timeout=1.0: port == 8001
    try:
        assert ctl.expected_background() == (HOST, 8001)
        ctl.port_open = lambda *a, **k: False
        assert ctl.expected_background() == (HOST, 8000), "全不通时回落主实例报错"
    finally:
        ctl.port_open = old


def test_background_key_keeps_the_ini_shape():
    """只换括号里的内容：写成 ((…)) 会让 comfy-cli 的 jobs/run/logs 族直接崩。"""
    saved = (ctl.COMFY_CLI_HOME, ctl.port_open)
    with tempfile.TemporaryDirectory() as tmp:
        home = os.path.join(tmp, "comfy-cli")
        os.makedirs(home)
        cfg = os.path.join(home, "config.ini")
        with open(cfg, "w", encoding="utf-8") as fh:
            fh.write("[DEFAULT]\nenable_tracking = False\n\nbackground = (10.0.0.1, 8000, 1)\n")
        ctl.COMFY_CLI_HOME = home
        ctl.port_open = lambda *a, **k: True   # 判据按可达实例挑，这里假定都通
        try:
            assert HOST in ctl.set_background_key(HOST, shim.DEFAULT_PORTS[0])
            txt = open(cfg, encoding="utf-8").read()
            assert f"background = ({HOST}, 8000, 1)" in txt, txt
            assert "((" not in txt and "))" not in txt, txt
            assert ctl.background_key()[0], "改完必须能被自己的判据认过"
            # 已经畸形的写法（多括号）也要被整行纠正，而不是越改越歪
            with open(cfg, "w", encoding="utf-8") as fh:
                fh.write("[DEFAULT]\n\nbackground = ((10.0.0.1, 8000, 1))\n")
            assert HOST in ctl.set_background_key(HOST, shim.DEFAULT_PORTS[0])
            txt = open(cfg, encoding="utf-8").read()
            assert txt.strip().endswith(f"background = ({HOST}, 8000, 1)"), txt
            assert ctl.background_key()[0], "畸形写法修完仍要能被判据认过"
        finally:
            ctl.COMFY_CLI_HOME, ctl.port_open = saved
            ctl.clear_caches()


def test_remote_probe_caches_per_cluster():
    calls: list = []

    def stats(host, port, timeout=4.0):
        calls.append((host, port))
        return {"host": host, "port": port, "up": True, "version": "v", "os": "linux", "gpus": []}

    saved = (ctl.system_stats, ctl.port_open)
    ctl.system_stats = stats
    ctl.port_open = lambda *a, **k: True
    try:
        ctl.clear_caches()
        ctl.remote_probe()
        assert calls == [(HOST, p) for p in shim.DEFAULT_PORTS]
        ctl.remote_probe()
        assert len(calls) == len(shim.DEFAULT_PORTS), "TTL 窗口内不该再打远端"
        assert all(r["host"] == HOST for r in ctl.remote_probe())
    finally:
        ctl.system_stats, ctl.port_open = saved
        ctl.clear_caches()


def test_sync_background_cli_dry_run_and_write():
    """upstream sync-background：--dry-run/--json 只出计划，实跑只改 config.ini 的 background。"""
    saved = (ctl.COMFY_CLI_HOME, ctl.upstream_cluster, ctl.port_open)
    with tempfile.TemporaryDirectory() as tmp:
        home = os.path.join(tmp, "comfy-cli")
        os.makedirs(home)
        cfg = os.path.join(home, "config.ini")
        with open(cfg, "w", encoding="utf-8") as fh:
            fh.write("[DEFAULT]\nbackground = (10.0.0.1, 8000, 1)\n")
        ctl.COMFY_CLI_HOME = home
        ctl.upstream_cluster = lambda: [(HOST, p) for p in shim.DEFAULT_PORTS]
        ctl.port_open = lambda port, host="127.0.0.1", timeout=1.0: port == 8001
        try:
            for flag in ("dry_run", "json"):
                args = SimpleNamespace(action="sync-background", dry_run=flag == "dry_run",
                                       json=flag == "json")
                buf = io.StringIO()
                with contextlib.redirect_stdout(buf):
                    assert ctl.do_upstream(args) == 0
                assert f"({HOST}, 8001, 1)" in buf.getvalue()
                assert "10.0.0.1" in open(cfg, encoding="utf-8").read(), "dry-run/--json 不许写盘"

            args = SimpleNamespace(action="sync-background", dry_run=False, json=False)
            with contextlib.redirect_stdout(io.StringIO()) as buf:
                assert ctl.do_upstream(args) == 0
            assert f"background = ({HOST}, 8001, 1)" in buf.getvalue()
            assert ctl.background_key()[0]
            assert f"background = ({HOST}, 8001, 1)" in open(cfg, encoding="utf-8").read()
        finally:
            ctl.COMFY_CLI_HOME, ctl.upstream_cluster, ctl.port_open = saved
            ctl.clear_caches()


def test_upstream_status_reports_the_single_entry():
    saved = (ctl.COMFY_CLI_HOME, ctl.upstream_cluster, ctl.port_open)
    with tempfile.TemporaryDirectory() as tmp:
        home = os.path.join(tmp, "comfy-cli")
        os.makedirs(home)
        with open(os.path.join(home, "config.ini"), "w", encoding="utf-8") as fh:
            fh.write("[DEFAULT]\nbackground = (10.0.0.1, 8000, 1)\n")
        ctl.COMFY_CLI_HOME = home
        ctl.upstream_cluster = lambda: [(HOST, p) for p in shim.DEFAULT_PORTS]
        ctl.port_open = lambda *a, **k: True
        try:
            args = SimpleNamespace(action="status", dry_run=False, json=True)
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                assert ctl.do_upstream(args) == 0
            d = json.loads(buf.getvalue())
            assert d["host"] == HOST
            assert [p for _, p in d["cluster"]] == [8000, 8001, 8002]
            assert d["background"]["ok"] is False, "background 还指旧地址，status 必须如实报告"
        finally:
            ctl.COMFY_CLI_HOME, ctl.upstream_cluster, ctl.port_open = saved
            ctl.clear_caches()


if __name__ == "__main__":
    fns = [(k, v) for k, v in sorted(globals().items()) if k.startswith("test_")]
    for name, fn in fns:
        fn()
        print(f"✅ {name}")
    print(f"\n{len(fns)} 项通过（单入口上游 + background 同步）")
