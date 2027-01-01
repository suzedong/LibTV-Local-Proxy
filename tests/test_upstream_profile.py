"""内外网上游档案：同一批 4090 的局域网口 / 公网口，三条线读同一份文件。

锁死三件事：
  1. 缺档案或档案读坏 → 内置局域网口（公网口把无认证 ComfyUI 对外，默认绝不能漂过去）；
  2. 换档案 = 三个端口一起换（少一个就是半套环境，comfy-cli 的 models 族会随机失败）；
  3. ctl 的 background 判据与远端探测跟着档案走，且切档案后旧端口的缓存必须作废。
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
    # 认不出的档案 = 内置局域网口（公网口把无认证 ComfyUI 对外，默认绝不能自己漂过去）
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
    saved = shim.PROFILE_CONFIG
    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, "state", "upstream-profile.json")
        shim.PROFILE_CONFIG = path
        try:
            ctl.write_upstream_profile("wan")
            assert shim.read_upstream_profile()[0] == "wan"
            assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
            assert ctl.expected_background() == (WAN, shim.DEFAULT_PORTS[0])
        finally:
            shim.PROFILE_CONFIG = saved


def test_ctl_probe_and_background_follow_the_profile():
    calls: list = []

    def stats(host, port, timeout=4.0):
        calls.append((host, port))
        return {"host": host, "port": port, "up": True, "version": "v", "os": "linux", "gpus": []}

    saved_stats, saved_path = ctl.system_stats, shim.PROFILE_CONFIG
    ctl.system_stats = stats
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
            ctl.system_stats = saved_stats
            shim.PROFILE_CONFIG = saved_path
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
    saved = (ctl.COMFY_CLI_HOME, shim.PROFILE_CONFIG)
    with tempfile.TemporaryDirectory() as tmp:
        home = os.path.join(tmp, "comfy-cli")
        os.makedirs(home)
        cfg = os.path.join(home, "config.ini")
        with open(cfg, "w", encoding="utf-8") as fh:
            fh.write("[DEFAULT]\nenable_tracking = False\n\nbackground = (10.203.3.52, 8000, 1)\n")
        ctl.COMFY_CLI_HOME = home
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
            ctl.COMFY_CLI_HOME, shim.PROFILE_CONFIG = saved
            ctl.clear_caches()


if __name__ == "__main__":
    fns = [(k, v) for k, v in sorted(globals().items()) if k.startswith("test_")]
    for name, fn in fns:
        fn()
        print(f"✅ {name}")
    print(f"\n{len(fns)} 项通过（内外网上游档案）")
