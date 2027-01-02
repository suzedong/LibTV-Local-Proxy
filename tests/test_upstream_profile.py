"""双链路自动回退：10.203.3.52 / 121.17.49.99 是同一批 4090 的两条物理链路，业务上不区分。

锁死四件事：
  1. 偏好档案缺/读坏 → 内置默认链路，且不产生半套集群；
  2. resolve_cluster 逐实例挑可达入口（缓存 + 滞回），两条链路都断才回落偏好入口；
  3. ctl 的 background 判据与远端探测跟着实际选出的链路走，切偏好后旧缓存作废；
  4. comfy-cli background 不钉死失联的 8000，sync-background 可只改这一项。
"""
from __future__ import annotations

import json
import os
import stat
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "runtime"))
sys.path.insert(0, ROOT)
import ctl  # noqa: E402
import shim  # noqa: E402

LAN = shim.UPSTREAM_PROFILES["lan"]
WAN = shim.UPSTREAM_PROFILES["wan"]


def _profile(dirpath: str, profile: str) -> str:
    p = os.path.join(dirpath, "upstream-profile.json")
    with open(p, "w", encoding="utf-8") as fh:
        json.dump({"version": 1, "profile": profile}, fh)
    return p


def test_missing_profile_is_lan():
    name, cluster = shim.read_upstream_profile("/nonexistent/upstream-profile.json")
    assert name == shim.DEFAULT_PROFILE == "lan"
    assert cluster == [(LAN, p) for p in shim.DEFAULT_PORTS]


def test_wan_moves_every_port():
    with tempfile.TemporaryDirectory() as tmp:
        name, cluster = shim.read_upstream_profile(_profile(tmp, "wan"))
        assert name == "wan"
        assert [h for h, _ in cluster] == [WAN] * len(shim.DEFAULT_PORTS)
        assert [p for _, p in cluster] == list(shim.DEFAULT_PORTS)


def test_broken_profile_fields_never_yield_a_half_baked_cluster():
    # 认不出的档案 = 内置默认链路（不漂到未确认的入口）
    for body in ([1, 2], {"profile": "nope"}, {"profile": ""}):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "p.json")
            with open(path, "w", encoding="utf-8") as fh:
                json.dump(body, fh)
            name, cluster = shim.read_upstream_profile(path)
            assert name == "lan", body
            assert cluster == [(LAN, p) for p in shim.DEFAULT_PORTS], body
    # 坏字段按「没写」处理：留内置值，绝不落成空 host / 空端口表
    for body in ({"profile": "wan", "hosts": {"wan": ""}},
                 {"profile": "wan", "ports": "8000"}):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "p.json")
            with open(path, "w", encoding="utf-8") as fh:
                json.dump(body, fh)
            name, cluster = shim.read_upstream_profile(path)
            assert name == "wan" and cluster == [(WAN, p) for p in shim.DEFAULT_PORTS], body


def test_write_profile_roundtrip_is_0600():
    saved = (shim.PROFILE_CONFIG, ctl.port_open, shim._link_reachable)
    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, "state", "upstream-profile.json")
        shim.PROFILE_CONFIG = path
        ctl.port_open = lambda *a, **k: True
        shim._link_reachable = lambda *a, **k: True   # 偏好链路即实际链路，隔离真实链路通断
        try:
            ctl.write_upstream_profile("wan")
            assert shim.read_upstream_profile()[0] == "wan"
            assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
            assert ctl.expected_background() == (WAN, shim.DEFAULT_PORTS[0])
        finally:
            shim.PROFILE_CONFIG, ctl.port_open = saved[0], saved[1]
            shim._link_reachable = saved[2]
            ctl.clear_caches()


def test_ctl_probe_and_background_follow_the_profile():
    calls: list = []

    def stats(host, port, timeout=4.0):
        calls.append((host, port))
        return {"host": host, "port": port, "up": True, "version": "v", "os": "linux", "gpus": []}

    saved = (ctl.system_stats, shim.PROFILE_CONFIG,
             shim._link_reachable, ctl.port_open)
    ctl.system_stats = stats
    shim._link_reachable = lambda *a, **k: True   # 隔离真实链路通断，专测档案/缓存语义
    ctl.port_open = lambda *a, **k: True
    with tempfile.TemporaryDirectory() as tmp:
        shim.PROFILE_CONFIG = _profile(tmp, "lan")
        try:
            ctl.clear_caches()
            assert [h for h, _ in ctl.upstream_cluster()] == [LAN] * 3
            ctl.remote_probe()
            assert calls == [(LAN, p) for p in shim.DEFAULT_PORTS]
            assert all(r["host"] == LAN for r in ctl.remote_probe())
            assert calls == [(LAN, p) for p in shim.DEFAULT_PORTS], "TTL 窗口内不该再打远端"

            with open(shim.PROFILE_CONFIG, "w", encoding="utf-8") as fh:
                json.dump({"version": 1, "profile": "wan"}, fh)
            calls.clear()
            ups = ctl.remote_probe()                    # 档案换了：旧地址的缓存必须作废
            assert calls == [(WAN, p) for p in shim.DEFAULT_PORTS], "切档案后仍在吃旧缓存"
            assert all(r["host"] == WAN for r in ups)
            assert ctl.expected_background() == (WAN, shim.DEFAULT_PORTS[0])
        finally:
            ctl.system_stats, shim.PROFILE_CONFIG = saved[:2]
            shim._link_reachable, ctl.port_open = saved[2:]
            ctl.clear_caches()


def test_switch_refuses_unknown_profile():
    saved = (shim.PROFILE_CONFIG, shim.UPSTREAM_CONFIG)
    with tempfile.TemporaryDirectory() as tmp:
        shim.PROFILE_CONFIG = _profile(tmp, "lan")
        shim.UPSTREAM_CONFIG = os.path.join(tmp, "shim-upstream.json")   # 没有 sidecar
        try:
            try:
                ctl.upstream_switch("nope", dry_run=True)
                raise AssertionError("未知档案必须拒绝")
            except ctl.Refused as exc:
                assert "lan" in str(exc) and "wan" in str(exc)
        finally:
            shim.PROFILE_CONFIG, shim.UPSTREAM_CONFIG = saved


def test_sidecar_pin_blocks_the_switch():
    """sidecar 盖过档案 → 切了只动两条线，通路 1 还在旧地址；必须拒绝而不是半刀切。"""
    saved = (shim.PROFILE_CONFIG, shim.UPSTREAM_CONFIG)
    with tempfile.TemporaryDirectory() as tmp:
        shim.PROFILE_CONFIG = _profile(tmp, "lan")
        pin = os.path.join(tmp, "shim-upstream.json")
        with open(pin, "w", encoding="utf-8") as fh:
            fh.write("{}")
        shim.UPSTREAM_CONFIG = pin
        try:
            try:
                ctl.upstream_switch("wan", dry_run=True)
                raise AssertionError("sidecar 钉死时必须拒绝")
            except ctl.Refused as exc:
                assert "钉死" in str(exc), exc
        finally:
            shim.PROFILE_CONFIG, shim.UPSTREAM_CONFIG = saved


def test_background_key_keeps_the_ini_shape():
    """只换括号里的内容：写成 ((…)) 会让 comfy-cli 的 jobs/run/logs 族直接崩。"""
    saved = (ctl.COMFY_CLI_HOME, shim.PROFILE_CONFIG, ctl.port_open, shim._link_reachable)
    with tempfile.TemporaryDirectory() as tmp:
        home = os.path.join(tmp, "comfy-cli")
        os.makedirs(home)
        cfg = os.path.join(home, "config.ini")
        with open(cfg, "w", encoding="utf-8") as fh:
            fh.write("[DEFAULT]\nenable_tracking = False\n\nbackground = (10.203.3.52, 8000, 1)\n")
        ctl.COMFY_CLI_HOME = home
        ctl.port_open = lambda *a, **k: True   # 判据按可达实例挑，这里假定两条链路都通
        shim._link_reachable = lambda *a, **k: True
        shim.PROFILE_CONFIG = _profile(tmp, "wan")
        try:
            assert WAN in ctl.set_background_key(WAN, shim.DEFAULT_PORTS[0])
            txt = open(cfg, encoding="utf-8").read()
            assert f"background = ({WAN}, 8000, 1)" in txt, txt
            assert "((" not in txt and "))" not in txt, txt
            assert ctl.background_key()[0], "改完必须能被自己的判据认过"
            # 已经畸形的写法（多括号）也要被整行纠正，而不是越改越歪
            with open(cfg, "w", encoding="utf-8") as fh:
                fh.write("[DEFAULT]\n\nbackground = ((10.0.0.1, 8000, 1))\n")
            assert WAN in ctl.set_background_key(WAN, shim.DEFAULT_PORTS[0])
            txt = open(cfg, encoding="utf-8").read()
            assert txt.strip().endswith(f"background = ({WAN}, 8000, 1)"), txt
            assert ctl.background_key()[0], "畸形写法修完仍要能被判据认过"
        finally:
            ctl.COMFY_CLI_HOME, shim.PROFILE_CONFIG = saved[0], saved[1]
            ctl.port_open, shim._link_reachable = saved[2], saved[3]
            ctl.clear_caches()


def test_resolve_cluster_fails_over_per_instance_between_two_links():
    """同一批实例的两条物理链路：逐端口挑可达入口，VPN 断连也不用手切档案。"""
    import socket
    # 用本机两个回环地址（IPv4/IPv6）模拟两条链路的 3 个端口：
    # linkA(偏好) 8000 不通、8001/8002 通；linkB 8000/8001/8002 全通
    link_a, link_b = "127.0.0.1", "::1"
    srv = {}
    for host, ports in ((link_a, (8001, 8002)), (link_b, (8000, 8001, 8002))):
        for port in ports:
            s = socket.socket(socket.AF_INET6 if ":" in host else socket.AF_INET)
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            s.bind((host, port))
            s.listen(2)
            srv[(host, port)] = s
    old = (shim.read_profile_hosts, shim._LINK_CACHE)
    shim.read_profile_hosts = lambda path="": ("preferred",
                                               {"preferred": link_a, "backup": link_b},
                                               [8000, 8001, 8002])
    shim._LINK_CACHE = {"key": None, "ts": 0.0, "cluster": [], "chosen": {}}
    try:
        got = shim.resolve_cluster(force=True, timeout=0.3)
        assert got == [(link_b, 8000), (link_a, 8001), (link_a, 8002)], got
        # 滞回：下次仍留在已在用的链路上，不来回抖
        assert shim.resolve_cluster(timeout=0.3) == got
        # 两条链路全断的端口回落偏好入口（让上层照常报 unreachable，不换实例）
        shim.read_profile_hosts = lambda path="": ("preferred",
                                                   {"preferred": link_a, "backup": link_b},
                                                   [8999])
        assert shim.resolve_cluster(force=True, timeout=0.3) == [(link_a, 8999)]
    finally:
        shim.read_profile_hosts, shim._LINK_CACHE = old
        for s in srv.values():
            s.close()


def test_expected_background_avoids_down_instance():
    """background 不钉死失联的 8000：挑当前可达的实例，让 comfy-mcp 继续可用。"""
    old = (ctl.upstream_state, shim.resolve_cluster, ctl.port_open)
    ctl.upstream_state = lambda: {"profile": "wan", "cluster":
                                  [("121.17.49.99", 8000), ("121.17.49.99", 8001),
                                   ("121.17.49.99", 8002)]}
    shim.resolve_cluster = lambda *a, **k: ctl.upstream_state()["cluster"]
    ctl.port_open = lambda port, host="127.0.0.1", timeout=1.0: port == 8001
    try:
        assert ctl.expected_background() == ("121.17.49.99", 8001)
        ctl.port_open = lambda port, host="127.0.0.1", timeout=1.0: False
        assert ctl.expected_background() == ("121.17.49.99", 8000), "全不通时回落主实例报错"
    finally:
        ctl.upstream_state, shim.resolve_cluster, ctl.port_open = old


def test_sync_background_cli_dry_run_and_write():
    """upstream sync-background：--dry-run/--json 只出计划，实跑只改 config.ini 的 background。"""
    import contextlib
    import io
    from types import SimpleNamespace

    saved = (ctl.COMFY_CLI_HOME, ctl.upstream_state, shim.resolve_cluster, ctl.port_open)
    with tempfile.TemporaryDirectory() as tmp:
        home = os.path.join(tmp, "comfy-cli")
        os.makedirs(home)
        cfg = os.path.join(home, "config.ini")
        with open(cfg, "w", encoding="utf-8") as fh:
            fh.write("[DEFAULT]\nbackground = (10.203.3.52, 8000, 1)\n")
        ctl.COMFY_CLI_HOME = home
        ctl.upstream_state = lambda: {"profile": "wan", "cluster":
                                      [(WAN, p) for p in shim.DEFAULT_PORTS]}
        shim.resolve_cluster = lambda *a, **k: ctl.upstream_state()["cluster"]
        ctl.port_open = lambda port, host="127.0.0.1", timeout=1.0: port == 8001
        try:
            for flag in ("dry_run", "json"):
                args = SimpleNamespace(action="sync-background", dry_run=flag == "dry_run",
                                       json=flag == "json")
                buf = io.StringIO()
                with contextlib.redirect_stdout(buf):
                    assert ctl.do_upstream(args) == 0
                assert f"({WAN}, 8001, 1)" in buf.getvalue()
                assert "10.203.3.52" in open(cfg, encoding="utf-8").read(), "dry-run/--json 不许写盘"

            args = SimpleNamespace(action="sync-background", dry_run=False, json=False)
            with contextlib.redirect_stdout(io.StringIO()) as buf:
                assert ctl.do_upstream(args) == 0
            assert f"background = ({WAN}, 8001, 1)" in buf.getvalue()
            assert ctl.background_key()[0]
            assert f"background = ({WAN}, 8001, 1)" in open(cfg, encoding="utf-8").read()
        finally:
            ctl.COMFY_CLI_HOME, ctl.upstream_state, shim.resolve_cluster, ctl.port_open = saved
            ctl.clear_caches()


if __name__ == "__main__":
    fns = [(k, v) for k, v in sorted(globals().items()) if k.startswith("test_")]
    for name, fn in fns:
        fn()
        print(f"✅ {name}")
    print(f"\n{len(fns)} 项通过（双链路自动回退）")
