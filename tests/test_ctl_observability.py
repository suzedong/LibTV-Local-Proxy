#!/usr/bin/env python3
"""ctl.py 观察层的回归：日志游标、锚点指纹缓存、远端退避、体检 TTL、一屏取数的 parse-once。

自己造小 JSONL fixture 到临时目录并改 `ctl.LOGS`，绝不写生产日志目录；也不伪造 ComfyUI 契约
fixture —— 那是 /tmp/h3_probe 的领域（LibTV-DESIGN §9）。
判据：游标（增量读）结果必须与「此刻冷读」逐事件相等，并且与改动前那套 read_tail+parse 复刻相等。

跑法：H3_LOG_DIR=/tmp/h3_test_logs python3 tests/test_ctl_observability.py
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import shutil
import sys
import tempfile
import time

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, ROOT)
# 本文件既要测「缓存命中」也要测「旁路后一定现跑」，所以缓存开关只在用例里显式翻转，
# 不吃外部环境变量（门禁可以默认 export H3_CTL_NO_CACHE=1，这里必须能覆盖它）。
os.environ.pop("H3_CTL_NO_CACHE", None)
import ctl  # noqa: E402

_TMP: list[str] = []


def tmpdir(tag: str) -> str:
    d = tempfile.mkdtemp(prefix=f"h3_obs_{tag}_")
    _TMP.append(d)
    return d


def stamp(t: float) -> str:
    """事件流里那种 UTC + Z 的 ts（ctl._epoch 认这个形态）。"""
    ms = int(round((t % 1) * 1000)) % 1000
    return f"{time.strftime('%Y-%m-%dT%H:%M:%S', time.gmtime(t))}.{ms:03d}Z"


def line(src: str, msg: str, t: float, seq: int, lvl: str = "info",
         data: dict | None = None, scope: str = "") -> str:
    d = {"ts": stamp(t), "src": src, "lvl": lvl, "msg": msg, "seq": seq, "pid": 4242,
         "data": data if data is not None else {"k": msg}}
    if scope:
        d["scope"] = scope
    return json.dumps(d, ensure_ascii=False) + "\n"


def write(path: str, text: str, mtime: float | None = None) -> None:
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(text)
    if mtime is not None:
        os.utime(path, (mtime, mtime))


def append(path: str, text: str) -> None:
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(text)


def sig(evs: list[dict]) -> list[tuple]:
    """事件签名：判「逐事件相等」比这个，别比 dict（多带 _t/_file 会永远不等）。"""
    return [(e.get("ts"), e.get("src"), e.get("msg"), e.get("lvl"), e.get("seq")) for e in evs]


def legacy_lines(path: str, max_bytes: int = 3_000_000) -> list[str]:
    """改动前 read_tail 的逐字复刻。"""
    try:
        size = os.path.getsize(path)
        with open(path, "rb") as fh:
            if size > max_bytes:
                fh.seek(size - max_bytes)
            lines = fh.read().decode("utf-8", "replace").splitlines()
        return lines[1:] if size > max_bytes else lines
    except OSError:
        return []


def legacy_parse(files: list[str], cutoff: str = "") -> list[dict]:
    """改动前 parse_events 的逐字复刻（游标重写不许改变它的语义）。"""
    evs, cut = [], ctl._epoch(cutoff) if cutoff else 0.0
    for f in files:
        for ln in legacy_lines(f):
            ln = ln.strip()
            if not ln.startswith("{"):
                continue
            try:
                d = json.loads(ln)
            except ValueError:
                continue
            t = ctl._epoch(d.get("ts"))
            if cut and t < cut:
                continue
            if d.get("src") == "main":
                s, m = str(d.get("scope", "")), str(d.get("msg", ""))
                if not any(s.startswith(p) for p in ctl.MAIN_SCOPES) \
                        and not any(k in m for k in ctl.MAIN_MSGS):
                    continue
            d["_file"] = os.path.basename(f)
            d["_t"] = t
            evs.append(d)
    evs.sort(key=lambda d: (d["_t"], d.get("seq", 0)))
    return evs


def log_dir(tag: str = "logs") -> str:
    """把 ctl.LOGS 指到临时目录（source_glob 每次现读这个全局），并作废所有缓存。"""
    d = tmpdir(tag)
    ctl.LOGS = d
    ctl.clear_caches()
    return d


class fake:
    """临时替换 ctl 上的一个名字，退出时还原（含异常路径）。"""

    def __init__(self, **kw):
        self.kw = kw

    def __enter__(self):
        self.saved = {k: getattr(ctl, k) for k in self.kw}
        for k, v in self.kw.items():
            setattr(ctl, k, v)
        return self

    def __exit__(self, *exc):
        for k, v in self.saved.items():
            setattr(ctl, k, v)
        return False


# --------------------------------------------------------------------------- 日志游标

def test_cursor_equals_cold_read_and_legacy():
    """增量游标必须与「此刻冷读」以及旧实现逐事件相等，含尾部窗口边界与半行。"""
    now = time.time()
    d = log_dir()
    p = os.path.join(d, "h3-shim.log")
    write(p, "".join(line("shim", "heartbeat", now - 60 - i, i) for i in range(300)))

    cold = ctl.parse_events([p], "")
    assert len(cold) == 300
    assert sig(cold) == sig(legacy_parse([p], "")), "冷读先要等于旧实现，否则增量比对没意义"

    # 追加：第二次取数只读新增字节，结果必须等于「此刻冷读」
    append(p, "".join(line("shim", "heartbeat", now - i / 10.0, 1000 + i) for i in range(50)))
    warm = sig(ctl.parse_events([p], ""))
    ctl.clear_caches()
    assert warm == sig(ctl.parse_events([p], "")), "追加后游标结果 != 冷读结果"
    assert warm == sig(legacy_parse([p], "")), "追加后游标结果 != 旧实现"
    assert len(warm) == 350

    # 没换行结尾的那行先不算一行，补完只算一次
    raw = line("shim", "halfline", now, 7)
    append(p, raw[:-1])
    mid = ctl.parse_events([p], "")
    assert all(e["msg"] != "halfline" for e in mid), "未结束的半行不该被当成一行"
    append(p, raw[-1:])
    done = ctl.parse_events([p], "")
    assert sum(1 for e in done if e["msg"] == "halfline") == 1, "补完的半行必须只解析一次"
    assert sig(done) == sig(legacy_parse([p], "")), "补完后仍要与旧实现相等"

    # 窗口小到只剩尾部：seek 边界必须与旧实现落在同一条线上
    small = os.path.getsize(p) // 3
    expect = []
    for ln in legacy_lines(p, small):
        ln = ln.strip()
        if ln.startswith("{"):
            d2 = json.loads(ln)
            expect.append((d2["ts"], d2["src"], d2["msg"], d2["lvl"], d2["seq"]))
    assert expect and sig(ctl.tail_events(p, max_bytes=small)) == expect, "尾部窗口边界不一致"
    # 再来一次增量 + 一次冷读，仍要相等
    append(p, line("shim", "heartbeat", now + 1, 2000))
    got = sig(ctl.tail_events(p, max_bytes=small))
    ctl.clear_caches()
    assert got == sig(ctl.tail_events(p, max_bytes=small))

    # 窗口 >= 文件大小时第一行必须留（旧实现 seek 0 → 不丢行）
    size = os.path.getsize(p)
    assert len(ctl.tail_events(p, max_bytes=size)) == len(ctl.tail_events(p, max_bytes=size + 1))


def test_cursor_rotation_and_truncate():
    """日志是编号轮转的：换 inode / 被换小 / 被删都必须退回冷读，不许吐旧缓存。"""
    now = time.time()
    d = log_dir()
    p = os.path.join(d, "main.log")
    write(p, "".join(line("main", "reconcile", now - 30 - i, i, scope="host.local-h3")
                     for i in range(20)))
    assert len(ctl.parse_events([p], "")) == 20

    # 轮转：同名不同 inode（老文件被换走，新文件顶上）
    other = os.path.join(d, "incoming.log")
    write(other, "".join(line("main", "root claim", now - i, i, scope="host.local-h3")
                         for i in range(5)))
    os.replace(other, p)
    warm = ctl.parse_events([p], "")
    assert len(warm) == 5, f"换 inode 后还留着旧 inode 的事件：{len(warm)}"
    assert sig(warm) == sig(legacy_parse([p], "")), "轮转后结果不对"

    # 截断：同 inode 但更短（游标已经越过文件末尾）
    write(p, line("main", "runtime-crashed", now, 1, scope="host.local-h3"))
    warm = ctl.parse_events([p], "")
    assert len(warm) == 1 and warm[0]["msg"] == "runtime-crashed"

    # 非 JSON 行（stderr 兜底）与空文件都不能把游标带崩
    append(p, "not json at all\n\n")
    assert len(ctl.parse_events([p], "")) == 1
    os.remove(p)
    assert ctl.parse_events([p], "") == []
    assert p not in ctl._TAIL_CACHE, "文件被删就该把游标丢掉"


def test_main_whitelist_and_since_window():
    """主进程白名单、--since 过滤与 _t/_file 注入都不许被游标改变。"""
    now = time.time()
    d = log_dir()
    files = {
        "main.log": "".join([
            line("main", "product.business", now - 10, 1, scope="product.business"),   # 白名单外，必须丢
            line("main", "h3-observation-failed", now - 10, 2, lvl="warn", scope="host.local-h3"),
            line("main", "runtime-start-timeout", now - 4000, 3, lvl="error", scope="x.y"),
        ]),
        "h3-shim.log": line("shim", "start", now - 5000, 4) + line("shim", "heartbeat", now - 5, 5),
        "h3-proxy.log": line("proxy", "connect", now - 5, 6),
    }
    for i, (name, body) in enumerate(sorted(files.items())):
        write(os.path.join(d, name), body, mtime=now - i)      # mtime 要不同，sources() 按它排序

    srcs = ctl.sources(["shim", "proxy", "main"])
    assert set(srcs) == {"shim", "proxy", "main"}
    assert [os.path.basename(f) for f in srcs["main"]] == ["main.log"]
    everything = [f for fs in srcs.values() for f in fs]
    got = ctl.parse_events(everything, "")
    assert sig(got) == sig(legacy_parse(everything, ""))
    assert "product.business" not in [e["msg"] for e in got], "主进程白名单失效"
    assert {e["_file"] for e in got} == {"main.log", "h3-shim.log", "h3-proxy.log"}

    win = ctl.parse_events(everything, ctl.since_iso("30m"))
    assert sorted(e["msg"] for e in win) == sorted(["h3-observation-failed", "heartbeat", "connect"]), \
        [e["msg"] for e in win]

    # 每个源 × 每个窗口 × 折叠/级别过滤：与旧实现逐组相等（3×4 组 × 3 个过滤）
    keeps = (lambda e: True,
             lambda e: not ctl.is_noise_event(e),
             lambda e: ctl.LVL_ORDER.get(str(e.get("lvl")), 1) >= ctl.LVL_ORDER["warn"])
    for want in ("shim", "proxy", "main"):
        fs = srcs[want] + srcs["shim"] + srcs["proxy"] + srcs["main"]
        for cut in ("", ctl.since_iso("30m"), ctl.since_iso("24h")):
            new, old = ctl.parse_events(fs, cut), legacy_parse(fs, cut)
            assert sig(new) == sig(old), f"{want} since={cut!r} 游标结果与旧实现不等"
            for keep in keeps:
                assert sig([e for e in new if keep(e)]) == sig([e for e in old if keep(e)])


def test_no_cache_bypasses_cursor():
    """--no-cache / H3_CTL_NO_CACHE=1：日志游标既不沿用也不写入。"""
    now = time.time()
    d = log_dir()
    p = os.path.join(d, "h3-shim.log")
    write(p, line("shim", "heartbeat", now, 1))
    ctl._NO_CACHE = True
    try:
        assert len(ctl.parse_events([p], "")) == 1
        assert ctl._TAIL_CACHE == {}, "旁路时不许写游标缓存"
        append(p, line("shim", "heartbeat", now, 2))
        assert len(ctl.parse_events([p], "")) == 2
    finally:
        ctl._NO_CACHE = False
    assert len(ctl.parse_events([p], "")) == 2 and ctl._TAIL_CACHE, "旁路关掉后要重新起游标"


# --------------------------------------------------------------------------- 锚点缓存

def ar_report(bad: bool = False) -> dict:
    return {"targets": {"/asar/a": {"anchors": {
        "锚点 1": "DRIFT" if bad else "PATCHED",
        "锚点 2": "PATCHED",
        "受管 python.exe (runtime/shim.py)": "STALE" if bad else "OK",
    }}}}


def test_anchor_cache_keyed_by_content():
    d = tmpdir("anchor")
    exe = os.path.join(d, "runtime", "r1", "python_embeded", "python.exe")
    os.makedirs(os.path.dirname(exe))
    write(exe, "#!/usr/bin/python3\n")
    calls = {"n": 0}

    def report(targets):
        calls["n"] += 1
        return ar_report(bad=calls["n"] > 1)

    bs = [{"path": "/app/A", "asar": "/asar/a", "sha": "abc", "pids": [], "mtime": 0}]
    with fake(MANAGED_EXE=os.path.join(d, "runtime", "*", "python_embeded", "python.exe"),
              anchors_report=report):
        first = ctl.anchor_checks(bs)
        assert calls["n"] == 1
        names = [r["name"] for r in first]
        assert "补丁锚点 :: 副本 A" in names, names
        assert "受管 shim == runtime/shim.py" in names, "这行 verify_patch 里根本没有，得自己补"
        assert not any("cached_s" in r for r in first), "第一次判定不许标成缓存"

        again = ctl.anchor_checks(bs)
        assert calls["n"] == 1, "内容指纹没变却重跑了 verify_patch"
        assert all("cached_s" in r for r in again), "沿用缓存必须标出来（TUI 底栏要显示体检年龄）"

        os.utime(exe, (time.time() + 10, time.time() + 10))   # 受管副本变 → 指纹变
        ctl.anchor_checks(bs)
        assert calls["n"] == 2, "受管 python.exe 变了必须重跑锚点"

        n = calls["n"]
        ctl.anchor_checks(bs, force=True)
        ctl._NO_CACHE = True
        try:
            ctl.anchor_checks(bs)
        finally:
            ctl._NO_CACHE = False
        assert calls["n"] == n + 2, "force 与旁路都要绕过锚点缓存"

        bad = [r for r in ctl.anchor_checks(bs, force=True) if r["level"] == ctl.ERR]
        assert sorted(r["name"] for r in bad) == ["受管 shim == runtime/shim.py", "补丁锚点 :: 副本 A"], \
            "漂移要落到级别上"

        # verify_patch 偶发跑挂：错误态不许进缓存，否则一次失败会糊掉后面 5 分钟
        boom = {"n": 0}

        def broken(targets):
            boom["n"] += 1
            return {"error": "verify_patch boom"} if boom["n"] == 1 else ar_report()

        ctl.clear_caches()
        with fake(anchors_report=broken):
            r1 = ctl.anchor_checks(bs)
            assert r1[0]["name"] == "补丁锚点" and r1[0]["level"] == ctl.ERR, r1
            r2 = ctl.anchor_checks(bs)
            assert boom["n"] == 2, "错误态被缓存了：第二次没现跑"
            assert r2[0]["name"].startswith("补丁锚点 ::")


# --------------------------------------------------------------------------- 远端退避

def test_remote_backoff_only_for_failures():
    base = {"host": "h", "up": True, "version": "v", "os": "linux",
            "gpus": [{"name": "RTX 4090", "vram_free_gb": 20.0, "vram_total_gb": 24.0}]}
    state = {"down": False, "n": []}

    def stats(host, port, timeout=4.0):
        state["n"].append(port)
        if state["down"]:
            return dict(base, host=host, port=port, up=False, error="boom")
        return dict(base, host=host, port=port)

    # REMOTE_TTL=0：这一例只考退避，成功后的复用窗口交给 test_remote_success_ttl
    with fake(system_stats=stats, REMOTE_TTL=0.0, REMOTE_BACKOFF=(0.3, 0.6, 1.2, 2.4, 4.8)):
        ctl.clear_caches()
        ups = ctl.remote_probe()
        assert state["n"] == [8000, 8001, 8002]
        assert all(u["up"] and "cached_s" not in u for u in ups), "成功态不该带 cached_s"
        assert ctl._REMOTE_CACHE["fail"] == {8000: 0, 8001: 0, 8002: 0}, "成功必须清零退避计数"

        state["down"] = True
        ups = ctl.remote_probe()
        assert len(state["n"]) == 6 and all(not u["up"] for u in ups)
        state["n"].clear()
        ups = ctl.remote_probe()
        assert state["n"] == [], "退避期间还在打远端"
        assert all("cached_s" in u and u["retry_in"] > 0 for u in ups)

        ctl.remote_probe(force=True)
        assert len(state["n"]) == 3, "force 要绕过退避"
        state["n"].clear()
        ctl._NO_CACHE = True
        try:
            ctl.remote_probe()
        finally:
            ctl._NO_CACHE = False
        assert len(state["n"]) == 3, "旁路时退避必须失效"

        # 恢复后退避计数清零：下次再失败从最短一档开始，不会一路滚到 60 s
        state["down"] = False
        ctl.remote_probe(force=True)
        assert ctl._REMOTE_CACHE["fail"] == {8000: 0, 8001: 0, 8002: 0}
        state["n"].clear()
        state["down"] = True
        ctl.remote_probe()
        assert max(ctl._REMOTE_CACHE["fail"].values()) == 1
        state["n"].clear()
        time.sleep(0.35)                               # 退避到点就重试
        ctl.remote_probe()
        assert len(state["n"]) == 3, "退避到期后没重试"


def test_remote_success_ttl():
    """成功后也要有复用窗口：TUI 把 refresh 调到 3 s 之后，没它就是每 3 s 三路 /system_stats。"""
    base = {"host": "h", "up": True, "version": "v", "os": "linux",
            "gpus": [{"name": "RTX 4090", "vram_free_gb": 20.0, "vram_total_gb": 24.0}]}
    state = {"down": False, "n": []}

    def stats(host, port, timeout=4.0):
        state["n"].append(port)
        if state["down"]:
            return dict(base, host=host, port=port, up=False, error="boom")
        return dict(base, host=host, port=port)

    with fake(system_stats=stats, REMOTE_TTL=0.4):
        ctl.clear_caches()
        ctl.remote_probe()
        assert len(state["n"]) == 3
        state["n"].clear()
        ups = ctl.remote_probe()                       # 窗口内：一律沿用
        assert state["n"] == [], f"TTL 内还在打远端：{state['n']}"
        assert all(u["up"] and u["cached_s"] >= 0 for u in ups)
        assert not any("retry_in" in u for u in ups), "成功态不该说「Ns 后重试」"

        state["down"] = True                           # 窗口内即便远端挂了也先沿用成功行
        ctl.remote_probe()
        assert state["n"] == [] and all(u["up"] for u in ctl.remote_probe())
        state["n"].clear()
        time.sleep(0.45)
        ups = ctl.remote_probe()                       # 窗口过了才现探，这才看得见失败
        assert len(state["n"]) == 3 and all(not u["up"] for u in ups)
        state["n"].clear()
        ctl.remote_probe(force=True)
        assert len(state["n"]) == 3, "force（r 键 / CLI doctor）要绕过 TTL"
        ctl._NO_CACHE = True
        try:
            state["n"].clear()
            ctl.remote_probe()
            assert len(state["n"]) == 3, "旁路时 TTL 必须失效"
        finally:
            ctl._NO_CACHE = False


# --------------------------------------------------------------------------- 体检缓存

def test_health_cache_ttl_force_and_isolation():
    calls = {"n": 0}

    def stub(force=False, probe_timeout=4.0):
        calls["n"] += 1
        return ([{"name": "补丁副本", "level": ctl.OK, "detail": "x", "hint": ""},
                 {"name": "正在生成的任务", "level": ctl.INFO, "detail": "stale", "hint": ""}],
                {"upstreams": [{"port": 8000, "up": True}], "recent": [], "running": [],
                 "bundles": []})

    with fake(doctor=stub):
        ctl.clear_caches()
        c1, e1, a1 = ctl.doctor_cached(ttl=60.0)
        c2, e2, a2 = ctl.doctor_cached(ttl=60.0)
        assert calls["n"] == 1, "ttl 内重跑体检"
        assert a1 == 0.0 and a2 > 0.0, "底栏的「体检 Ns 前」要能区分现跑与沿用"
        assert [c["name"] for c in c2].count("正在生成的任务") == 1, "缓存里的旧 running 行漏进来了"
        assert c1 is not c2, "沿用缓存时必须复制列表，别让调用方改到缓存本体"
        assert e2["upstreams"][0]["up"] is True and "bundles" in e2

        ctl.doctor_cached(ttl=0.0)
        assert calls["n"] == 2, "ttl 过期后没重跑"
        ctl.doctor_cached(ttl=60.0, force=True)
        assert calls["n"] == 3
        ctl._NO_CACHE = True
        try:
            ctl.doctor_cached(ttl=60.0)
        finally:
            ctl._NO_CACHE = False
        assert calls["n"] == 4, "旁路时体检必须现跑"

        # clear_caches 写错键 = 旧 extra 静默留着（不报错，但旁路只抹掉一半）
        ctl.clear_caches()
        assert set(ctl._HEALTH_CACHE) == {"ts", "checks", "extra"}, "clear_caches 写到了不存在的键"
        assert ctl._HEALTH_CACHE["checks"] == [] and ctl._HEALTH_CACHE["extra"] == {}
        assert ctl._TAIL_CACHE == {} and ctl._ANCHOR_CACHE["key"] is None
        assert ctl._COLD_STATUS == {"ts": 0.0, "st": None}, "冷半屏没被 clear_caches 抹掉"
        ctl.doctor_cached(ttl=60.0)
        assert calls["n"] == 5, "clear_caches 后没现跑"


def test_cold_half_is_reused_but_ledger_stays_hot():
    """刷新调小之后贵的那半屏按 TTL 复用，台账（五段视图的证据）仍然每 tick 现读。"""
    now = time.time()
    d = log_dir()
    write(os.path.join(d, "h3-shim.log"), line("shim", "heartbeat", now - 1, 1), mtime=now)
    calls = {"doctor": 0, "status": 0}

    def doctor_stub(force=False, probe_timeout=4.0):
        calls["doctor"] += 1
        return ([ck("补丁副本", ctl.OK)],
                {"upstreams": [], "recent": [], "running": [], "rows": [], "bundles": []})

    def status_stub(ups=None, bs=None, attempts=None):
        calls["status"] += 1
        return {"procs": {}, "bundles": [], "ports": {}, "attempts": attempts or [],
                "comfy_jobs": [], "logs": {}, "upstreams": [], "design": {}}

    task = os.path.join(tmpdir("tasks"), "a.json")
    running = json.dumps({"attemptId": "a1", "ordinal": 1, "phase": "running",
                          "createdAtMs": int((now - 30) * 1000)})
    done = json.dumps({"attemptId": "a1", "ordinal": 1, "phase": "succeeded",
                       "deliveredAtMs": int(now * 1000),
                       "createdAtMs": int((now - 30) * 1000)})
    with fake(doctor=doctor_stub, status=status_stub, TASKS=os.path.dirname(task)):
        ctl.clear_caches()
        write(task, running)
        s1 = ctl.screen(since="30m", want=("shim",), health_ttl=ctl.COLD_TTL)
        assert (calls["doctor"], calls["status"]) == (1, 1)
        assert len(s1["extra"]["running"]) == 1, "第一屏就该看得见 running"

        # 台账动了（提交 → 终态）：热半屏必须立刻跟上，冷半屏继续复用
        write(task, done)
        s2 = ctl.screen(since="30m", want=("shim",), health_ttl=ctl.COLD_TTL)
        assert (calls["doctor"], calls["status"]) == (1, 1), "TTL 内重跑了冷半屏"
        assert s2["extra"]["running"] == [], "台账没跟上：屏幕上还在报 running"
        assert s2["extra"]["recent"][0]["phase"] == "succeeded"

        # ttl<=0（snapshot 这类一次性命令）与 force（r 键）都不吃复用
        ctl.screen(since="30m", want=("shim",), health_ttl=0.0)
        assert (calls["doctor"], calls["status"]) == (2, 2), "snapshot 路径必须现跑"
        ctl.screen(since="30m", want=("shim",), health_ttl=ctl.COLD_TTL, force_health=True)
        assert (calls["doctor"], calls["status"]) == (3, 3), "r 键没作废冷半屏"
        ctl._NO_CACHE = True
        try:
            ctl.screen(since="30m", want=("shim",), health_ttl=ctl.COLD_TTL)
        finally:
            ctl._NO_CACHE = False
        assert (calls["doctor"], calls["status"]) == (4, 4), "旁路时冷半屏必须现跑"


def test_screen_reads_each_file_once():
    """一屏只解析一遍每个源；折叠/级别只作用于时间线，心跳不受 --src 影响（那三盏灯是安全闸门）。"""
    now = time.time()
    d = log_dir()
    write(os.path.join(d, "h3-shim.log"),
          line("shim", "start", now - 25, 1, data={"host_spawned": True})
          + line("shim", "heartbeat", now - 21, 2)
          + line("shim", "heartbeat", now - 1, 3), mtime=now)
    write(os.path.join(d, "h3-proxy.log"),
          line("proxy", "connection.opened", now - 3, 4) + line("proxy", "heartbeat", now - 2, 5),
          mtime=now - 1)
    write(os.path.join(d, "main.log"),
          line("main", "h3-observation-failed", now - 20, 6, lvl="error", scope="host.local-h3"),
          mtime=now - 2)

    seen: list[tuple] = []
    real_scan = ctl._scan_tail

    def counting(path, size, max_bytes, from_off):
        seen.append((os.path.basename(path), size, from_off))
        return real_scan(path, size, max_bytes, from_off)

    canned = {"procs": {}, "bundles": [], "ports": {}, "attempts": [], "comfy_jobs": {},
              "logs": {}, "upstreams": [{"port": 8000, "up": True, "gpus": []}],
              "design": {"responding": False, "managed": False}}

    def stub_doctor_cached(ttl, force=False):
        return ([{"name": "补丁副本", "level": ctl.OK, "detail": "x", "hint": ""}],
                {"upstreams": canned["upstreams"], "recent": [], "running": [], "bundles": []}, 1.0)

    allw = ("main", "shim", "proxy")
    with fake(_scan_tail=counting, doctor_cached=stub_doctor_cached,
              status=lambda ups=None, bs=None, attempts=None: canned):
        s = ctl.screen(since="30m", want=("main",), ev_max=10, level="", noise=False,
                       health_ttl=10.0, force_health=False)
        # 冷读：每个文件扫一次（parse-once），游标此后只读新增字节
        assert [(n, off is None) for n, _, off in sorted(seen)] == \
            [("h3-proxy.log", True), ("h3-shim.log", True), ("main.log", True)], seen
        assert [e["msg"] for e in s["events"]] == ["h3-observation-failed"], "时间线要守 --src"
        assert len(s["hb"]) == 5, f"三盏灯要 shim+proxy 两条流：{len(s['hb'])}"
        assert (s["window_err"], s["window_warn"]) == (1, 0)
        assert s["hidden_noise"] == 0

        seen.clear()
        s2 = ctl.screen(since="30m", want=allw, ev_max=10, level="", noise=True,
                        health_ttl=10.0)
        assert seen == [], "内容没变就不该再读盘（游标）"
        assert [e["msg"] for e in s2["events"]] == ["start", "heartbeat", "h3-observation-failed",
                                                    "connection.opened", "heartbeat", "heartbeat"], \
            [e["msg"] for e in s2["events"]]
        assert s2["hidden_noise"] == 0, "n 展开折叠时不该报「折叠掉 N 条」"

        s3 = ctl.screen(since="30m", want=allw, ev_max=10, level="", noise=False, health_ttl=10.0)
        assert [e["msg"] for e in s3["events"]] == ["start", "h3-observation-failed"]
        assert s3["hidden_noise"] == 4, "折叠掉的必须说明，否则分不清「没发生」还是「被滤掉」"

        s4 = ctl.screen(since="30m", want=allw, ev_max=10, level="error", noise=False,
                        health_ttl=10.0)
        assert [e["msg"] for e in s4["events"]] == ["h3-observation-failed"]
        assert s4["hidden_noise"] == 0 and len(s4["hb"]) == 5, "级别过滤不能关掉三盏灯"

        # 新增一行：只有那个文件被增量扫一次，from_off 是游标（不是 None=冷读）
        append(os.path.join(d, "h3-shim.log"), line("shim", "artifact.saved", now, 9))
        seen.clear()
        s5 = ctl.screen(since="30m", want=allw, ev_max=10, level="", noise=True, health_ttl=10.0)
        assert [n for n, _, _ in seen] == ["h3-shim.log"] and seen[0][2] is not None, seen
        assert s5["events"][-1]["msg"] == "artifact.saved"

        s6 = ctl.screen(since="5s", want=("main",), ev_max=10, level="", noise=False,
                        health_ttl=10.0)
        assert s6["events"] == [], "窗口外的事件不该进时间线"
        assert len(s6["hb"]) == 4, "窗口内只剩那 4 条 shim/proxy 事件（含刚追加的 artifact.saved）"


# --------------------------------------------------------------------------- 一屏渲染
def view(checks: list, want: tuple = ("shim", "proxy", "main")) -> dict:
    """只喂 render() 需要的字段：体检项现造，别为了渲染用例去跑真远端 / 真台账。"""
    return {"ts": time.time(), "since": "30m", "ev_max": 5, "want": list(want), "level": "",
            "checks": checks, "hb": [], "events": [], "noise": False, "hidden_noise": 0,
            "window_err": 0, "window_warn": 0, "health_age": 0.0,
            "extra": {"upstreams": [{"port": 8000, "up": True, "version": "0.49.3",
                                     "gpus": [{"vram_free_gb": 1.4, "vram_total_gb": 24.0}]}],
                      "running": [], "recent": [], "bundles": []},
            "status": {"procs": {"shim(主程序子进程)": [], "proxy.py": [7]}, "ports": {},
                       "comfy_jobs": [], "design": {"responding": False}}}


def ck(name: str, level: str, detail: str = "d", hint: str = "") -> dict:
    return {"name": name, "level": level, "detail": detail, "hint": hint}


def test_render_hidden_warn_summary():
    """底栏统计全部判定，正文只画其中几项：差额必须补成摘要行，画过的别重复。"""
    checks = [ck("远端 8000", ctl.WARN, "0.49.3 · 1.4/24.0 GB free", "显存吃紧：会互相排队"),
              ck("常驻 proxy 副本 == 工作区", ctl.WARN, "副本 sha 不同", "install-service --force"),
              ck("vendor 基线 == 已安装原版", ctl.OK)]
    lines = ctl.render(view(checks), 100, 0)
    assert sum(1 for ln in lines if "体检告警（正文没画的" in ln) == 1, lines
    hit = [ln for ln in lines if "常驻 proxy 副本" in ln]
    assert len(hit) == 1 and hit[0].lstrip().startswith("⚠"), hit
    assert any("install-service --force" in ln for ln in lines), "hint 要跟着落一行"
    # 「远端 」族已在显存条里（⚠ 吃紧），摘要不能再把它抄一遍
    assert sum(1 for ln in lines if "1.4/24.0 GB" in ln) == 1, lines
    assert any("体检 0 ERR / 2 WARN" in ln for ln in lines), lines
    # 底栏数全部判定（远端那条也算），摘要只补「正文画过」之外的那一条
    assert sum(1 for ln in lines if ln.startswith(" ⚠ ") and "副本 sha" in ln) == 1, lines

    bad = ctl.render(view(checks + [ck("正在生成的任务", ctl.ERR, "2 个 running")]), 100, 0)
    assert any(ln.lstrip().startswith("✗ 正在生成的任务") for ln in bad), bad
    assert any("体检 1 ERR / 2 WARN" in ln for ln in bad), bad

    # 全 OK：一节都不该出现（别为「没有问题」占屏）
    assert not any("体检告警" in ln for ln in ctl.render(view([ck("vendor 基线 == 已安装原版", ctl.OK)]), 100, 0))
    # Design 视图有意只看远端 + 18188，LibTV 的告警不在那里铺开
    d = ctl.render(view(checks, want=("design",)), 100, 0)
    assert not any("体检告警（正文没画的" in ln for ln in d), d
    assert any("按 f 切回 LibTV" in ln for ln in d), "Design 视图仍要把 LibTV 收成一行全局摘要"


def test_render_two_pages():
    """主屏只留状态 + 时间线；台账/端口与全量体检归明细页，两页合起来不许漏判定。"""
    checks = [ck("远端 8000", ctl.OK, "0.49.3 · 22.4/24.0 GB free"),
              ck("正在生成的任务", ctl.OK, "0 个 running / 共 28 个 attempt"),
              ck("补丁锚点 :: 副本", ctl.INFO, "11 针在位"),
              ck("comfy-cli background 键", ctl.WARN, "background 键丢失", "应为 (10.203.3.52, 8000, 1)")]
    s = view(checks)
    s["extra"]["recent"] = [{"ordinal": 28, "phase": "succeeded", "terminalReason": None,
                             "progress": None, "delivered": True}]
    s["status"]["comfy_jobs"] = [{"status": "completed", "host": "10.203.3.52",
                                  "port": 8000, "outputs": 3}]
    ops = ctl.render(s, 100, page="ops")
    det = ctl.render(s, 100, page="health")
    assert not any("通路 1 台账" in ln for ln in ops), "台账已挪到明细页，主屏要给时间线让高度"
    assert any("通路 1 台账" in ln for ln in det) and any("#28" in ln for ln in det), det
    assert any("通路 2 comfy job" in ln for ln in det) and any(
        "completed" in ln and "out=3" in ln for ln in det), det
    assert not any("时间线（" in ln for ln in det), "明细页不画时间线"
    assert sum(1 for ln in det if "体检全部判定（4 项" in ln) == 1, det
    # 页脚（含体检计数）在两页都在 —— 换页不该改变「能不能安全重部署」那句话
    assert sum(1 for ln in det if "体检 0 ERR / 1 WARN" in ln) == 1, det[-4:]
    assert any("体检 0 ERR / 1 WARN" in ln for ln in ops), ops[-4:]
    # 不变量：doctor 的每一项都能在某一页上找到（否则计数就成了无源之数）
    for c in checks:
        assert any(c["name"] in ln for ln in ops + det), c["name"]


# ------------------------------------------------------------------ 五段视图（人看的「卡在哪」）
def _row(ordinal, t0, delivered=None, **kw):
    """台账行的最小形状（字段来自 task_rows；这里只是喂判定，不写任何生产文件）。"""
    r = {"ordinal": ordinal, "attemptId": f"a{ordinal}", "file": f"x-{ordinal}.json",
         "phase": "published", "terminalReason": "published", "runtimeGeneration": 6,
         "createdAtMs": int(t0 * 1000),
         "deliveredAtMs": None if delivered is None else int(delivered * 1000),
         "delivered": delivered is not None, "duration": None, "resolution": None,
         "lastProgressPercent": None, "lastProgressStage": None, "progressAtMs": None,
         "edition": "lite", "capability": "t2v", "turbo": True}
    r.update(kw)
    return r


def _ev(src, msg, t, sid=None, data=None, lvl="info"):
    return {"src": src, "msg": msg, "sid": sid, "lvl": lvl, "data": data or {}, "_t": t,
            "seq": int(t), "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))}


def _stage_screen(rows, evs, now, running=()):
    return {"ts": now, "events": [], "hb": [], "all": [],
            "extra": {"rows": rows, "running": list(running), "recent": rows[:6]},
            "stage_evs": sorted(evs, key=lambda e: e["_t"])}


def _attempt_evs(t0, sid="aaaa", submitted=4.3, hist=196.9, back=199.7, released=201.0):
    return [_ev("shim", "start", t0 + 0.2), _ev("shim", "bootstrap", t0 + 0.2),
            _ev("shim", "attestation.sent", t0 + 2.9, sid),
            _ev("shim", "prompt.submitted", t0 + submitted, sid, {"prompt_id": "p1"}),
            _ev("shim", "heartbeat", t0 + 33, sid,
                {"requests": 40, "history_polls": 12, "backfilled": 0, "upstream_errors": 0}),
            _ev("shim", "heartbeat", t0 + 63, sid,
                {"requests": 70, "history_polls": 25, "backfilled": 1, "upstream_errors": 0,
                 "remote_value": 12, "remote_max": 20, "remote_at": t0 + 61.0,
                 "remote_node": "KSampler", "queue_remaining": 0}),
            _ev("shim", "history.normalized", t0 + hist, sid),
            _ev("shim", "output.backfilled", t0 + back, sid, {"namespace": "outputs/x"}),
            _ev("main", "h3-runtime-memory-released", t0 + released)]


def _live_evs(t0, sid="aaaa"):
    """①② 已经发生、③ 还在飞的通用前缀（③ 之后三段没有边界事件）。"""
    return [_ev("shim", "start", t0 + 0.2), _ev("shim", "bootstrap", t0 + 0.2),
            _ev("shim", "attestation.sent", t0 + 2.9, sid),
            _ev("shim", "prompt.submitted", t0 + 4.3, sid, {"prompt_id": "p1"})]


def _cohort(n, end_t):
    """n 次同类已交付 attempt，全程都 150 s（判定要现算 p50/p90，不能写死常量）。"""
    return [_row(30 - i, end_t - 150.0 - i * 60, end_t - i * 60) for i in range(n)]


def test_stage_finished_attempt_is_reviewable():
    """空闲那一屏要回答「上次那 3 分钟花在哪、跟同类比正常吗」，而不是留一行空判断。"""
    now, t0 = time.time(), time.time() - 5000
    rows = [_row(33, t0, t0 + 201.0)] + _cohort(15, now - 8000)
    st = ctl.stage_state(_stage_screen(rows, _attempt_evs(t0), now))
    el = {k: st["segs"][k]["el"] for k in ctl.SEG_KEYS}
    assert not st["na"].get("s1"), st["na"]
    assert abs(el["s1"] - 2.9) < 0.1 and abs(el["s2"] - 1.4) < 0.1, el
    assert abs(el["s3"] - 192.6) < 0.1 and abs(el["s4"] - 2.8) < 0.1, el
    # ⑤ 的边界取台账 deliveredAtMs（不是主进程那条内存释放），全程 = 台账跨度
    assert abs(el["s5"] - 1.3) < 0.1 and abs(st["total"] - 201.0) < 0.2, (el, st["total"])
    assert st["stats"]["n"] == 16 and st["stats"]["p50"] == 150.0, st["stats"]
    assert st["level"] == ctl.WARN and "慢在 ③ 远端执行" in st["why"], st["why"]
    assert st["segs"]["s5"]["msg"] == "task.delivered", st["segs"]["s5"]
    lines = ctl.stage_lines(st, 100)
    assert sum(1 for ln in lines if ln[:1] in "①②③④⑤") == 5, lines
    assert any("判断" in ln and "已交付" in ln for ln in lines), lines
    det = ctl.stage_lines(st, 100, True)
    assert any("心跳" in ln and "history_polls=25" in ln for ln in det), det
    assert not any("remote=None" in ln for ln in det), "旧 shim 没带远端计数就别画一串 None"


def test_stage_three_names_who_is_actually_busy():
    """③ 段占九成时间：「远端在跑 / 在排队 / 我方失联 / 只是被轮询驱动」必须是四种不同的话。"""
    now, t0 = time.time(), time.time() - 120
    run = _row(34, t0, None, phase="running", terminalReason=None)
    rows = [run] + _cohort(5, t0 - 60)
    hb = lambda t, polls: _ev("shim", "heartbeat", t, "aaaa",
                              {"requests": 30, "history_polls": polls, "backfilled": 0,
                               "upstream_errors": 0})

    def state(extra):
        return ctl.stage_state(_stage_screen(rows, _live_evs(t0) + extra, now, running=[run]))

    go = state([_ev("shim", "remote.progress", now - 10, "aaaa",
                    {"value": 7, "max": 20, "prompt_id": "p1", "via": "probe"})])
    assert go["key"] == "s3" and go["level"] == ctl.OK, (go["key"], go["level"], go["why"])
    assert "远端在跑：采样 7/20 · 帧 10s 前" in go["why"], go["why"]

    queued = state([_ev("shim", "remote.status", now - 5, "aaaa",
                        {"queue_remaining": 3, "via": "probe"})])
    assert queued["level"] == ctl.WARN and "远端在排队（queue_remaining=3）" in queued["why"], queued["why"]

    dead = state([hb(t0 + 20, 9)])
    assert dead["level"] == ctl.ERR and "没心跳 → 是我方 runtime 失联" in dead["why"], dead["why"]

    polling = state([hb(t0 + 100, 40), hb(t0 + 115, 48)])
    assert "LibTV 还在轮询（0.5/s）" in polling["why"], polling["why"]
    assert polling["segs"]["s3"]["state"] == "cur" and polling["segs"]["s5"]["state"] == "wait"
    # 只有本地轮询不算「远端在跑」：它走的是 polls_rate，不是活性帧
    assert "远端在跑" not in polling["why"], polling["why"]


def test_stage_unknown_start_is_a_hole_not_zero():
    """复用已在跑的托管环境时 ① 没有起点 —— 说「复用」，别画一条 0 秒的段骗人。"""
    now, t0 = time.time(), time.time() - 300
    run = _row(35, t0, None, phase="running", terminalReason=None)
    evs = [_ev("shim", "prompt.submitted", t0 + 1.0, "bb", {"prompt_id": "p2"}),
           _ev("shim", "remote.executing", now - 10, "bb", {"node": "KSampler", "prompt_id": "p2"}),
           _ev("shim", "heartbeat", t0 + 290, "bb", {"requests": 30, "history_polls": 60})]
    st = ctl.stage_state(_stage_screen([run] + _cohort(4, t0 - 60), evs, now, running=[run]))
    assert st["na"].get("s1") and st["segs"]["s1"]["el"] is None, st["segs"]["s1"]
    # ① 没有起点，② 就从台账 createdAt 起算 —— 那才是这次真的花掉的开销
    assert abs(st["segs"]["s2"]["el"] - 1.0) < 0.01, st["segs"]["s2"]
    assert st["segs"]["s3"]["state"] == "cur" and st["key"] == "s3", st["segs"]["s3"]
    assert "远端在跑" in st["why"] and "KSampler" in st["why"], st["why"]
    line1 = [ln for ln in ctl.stage_lines(st, 100) if ln.startswith("①")][0]
    assert "复用已在跑的 runtime" in line1, line1


def test_stage_failure_code_from_either_side_is_err():
    now, t0 = time.time(), time.time() - 200
    run = _row(36, t0, None, phase="running", terminalReason=None)
    rows, evs = [run] + _cohort(4, t0 - 60), _live_evs(t0)
    main = ctl.stage_state(_stage_screen(
        rows, evs + [_ev("main", "h3-observation-failed", t0 + 30, "aaaa",
                         {"failures": 1}, "warn")], now, running=[run]))
    assert main["level"] == ctl.ERR and "h3-observation-failed" in main["why"], main["why"]
    shimside = ctl.stage_state(_stage_screen(
        rows, evs + [_ev("shim", "upstream.error", t0 + 40, "aaaa",
                         {"path": "history", "status": 502}, "error")], now, running=[run]))
    assert shimside["level"] == ctl.ERR and "upstream.error" in shimside["why"], shimside["why"]
    # 失败码优先于活性：远端还在推帧也不能把 ERR 降成「看起来正常」
    both = ctl.stage_state(_stage_screen(
        rows, evs + [_ev("shim", "remote.progress", now - 3, "aaaa", {"value": 1, "max": 20}),
                     _ev("shim", "output.fetch_failed", t0 + 40, "aaaa", {"file": "a.mp4"})],
        now, running=[run]))
    assert both["level"] == ctl.ERR and "output.fetch_failed" in both["why"], both["why"]


def test_noise_folding_folds_polls_not_evidence():
    """折叠只为腾出时间线：③ 段的活性证据（remote.* / 探针）不许被折掉。"""
    now = time.time()
    evs = [_ev("shim", "ws.forwarded", now, data={"dirn": "up->client", "bytes": 512}),
           _ev("shim", "http.request", now, data={"path": "history", "status": 200}),
           _ev("shim", "http.request", now, data={"path": "system_stats", "status": 200}),
           _ev("shim", "http.request", now, data={"path": "history", "status": 500}),
           _ev("shim", "http.request", now, data={"path": "prompt", "status": 200}),
           _ev("shim", "remote.progress", now, "aaaa", {"value": 3, "max": 20}),
           _ev("shim", "ws.probe_open", now, "aaaa", {"prompt_id": "p"}),
           _ev("shim", "prompt.submitted", now, data={"prompt_id": "p"}),
           _ev("main", "h3-observation-heartbeat", now, data={"phase": "running"})]
    folded = [(e["msg"], (e.get("data") or {}).get("path"), (e.get("data") or {}).get("status"))
              for e in evs if ctl.is_noise_event(e)]
    assert folded == [("ws.forwarded", None, None), ("http.request", "history", 200),
                      ("http.request", "system_stats", 200)], folded
    run = _row(37, now - 100, None, phase="running", terminalReason=None)
    kept = [e for e in evs if not ctl.is_noise_event(e)]
    assert any(e["msg"] == "prompt.submitted" for e in kept), "② 的边界不许被折掉"
    assert any(e["msg"] == "remote.progress" for e in kept), "③ 的活性证据不许被折掉"
    st = ctl.stage_state(_stage_screen(
        [run] + _cohort(4, now - 160),
        _live_evs(now - 100) + [e for e in kept if e["msg"] in ("remote.progress", "ws.probe_open")],
        now, running=[run]))
    assert "采样 3/20" in st["why"], st["why"]


# --------------------------------------------------------------------------- Design 四段

DES_UP = "10.203.3.52:8001"


def _dreq(method: str, path: str, status: int, t: float, up: str = DES_UP,
          extra: dict | None = None, lvl: str = "info") -> dict:
    """design_proxy 的事件没有 attempt sid、也没有台账可归：四段的证据只有
    method / path / status / upstream（4xx 另带 responseBody 前 500 B）。"""
    d = {"method": method, "path": path, "status": status, "upstream": up}
    d.update(extra or {})
    return {"src": "design", "msg": "http.request", "lvl": lvl, "_t": t, "data": d}


def _design_screen(evs: list[dict], now: float, design: dict | None = None,
                   checks: list[dict] | None = None) -> dict:
    d = {"responding": True, "managed": True, "managedBy": "libtv-local-proxy", "pids": [81024],
         "version": "0.9.2", "buildId": "553ca14",
         "routes": {"exists": True, "savedAt": (now - 3) * 1000, "clients": 3, "prompts": 7,
                    "files": 11, "names": 4}}
    d.update(design or {})
    return {"ts": now, "status": {"design": d}, "extra": {"rows": []},
            "checks": checks if checks is not None else [], "design_evs": evs,
            "design_gw_evs": [], "events": [], "hb": [], "noise": [], "hidden_noise": 0,
            "stage_evs": [],
            "level": ctl.OK, "want": ("design",), "ev_max": 10}


def _polls(t0: float, t1: float, step: float = 1.5) -> list[dict]:
    """Design 前端打开着页面时每 ~1.5 s 轮一次 /history —— 只证明「还在等」，不证明在算。"""
    return [_dreq("GET", "/history", 200, t0 + i * step)
            for i in range(int((t1 - t0) / step))]


def _session(now: float, prompt_off: float, upload_off: float = 3.0) -> list[dict]:
    return ([_dreq("GET", "/object_info", 200, now - prompt_off - upload_off - 1),
             _dreq("POST", "/upload/image", 200, now - prompt_off - upload_off),
             _dreq("POST", "/prompt", 200, now - prompt_off),
             _dreq("GET", "/history", 200, now - prompt_off + 8)]
            + _polls(now - prompt_off + 8, now - 2))


def _seg_cols(lines: list[str]) -> list[tuple[int, int]]:
    """段行的（条形起点, 说明起点）按显示宽度量；两个屏必须给同一份答案。"""
    out = []
    for ln in lines:
        if ln[:1] not in "①②③④⑤" or not any(c in ln for c in "█░▓─"):
            continue
        bar = next(j for j, c in enumerate(ln) if c in "█░▓─")
        exp = next((p for p in (ln.find("预算 p50"), ln.find("内置经验"), ln.find("同类实测 p50"),
                                ln.find("同类 p50")) if p >= 0), None)
        if exp is not None:
            out.append((ctl.cells(ln[:bar]), ctl.cells(ln[:exp])))
    return out


def test_design_stage_covers_the_four_states():
    """③ 排队 / ③ 在跑 / 卡在 ① 素材 / 空闲复盘 —— 四屏都要有主角，不许留空判断行。"""
    now = time.time()
    q = ctl.design_stage_state(_design_screen(_session(now, 20), now))
    assert q["cur"] == "d3" and q["segs"]["d4"]["state"] == "wait", q["cur"]
    assert "多半在排队" in q["why"] and q["level"] == ctl.OK, q["why"]

    r = ctl.design_stage_state(_design_screen(_session(now, 178), now))
    assert r["cur"] == "d3" and "在出图量级" in r["why"], r["why"]
    assert r["level"] == ctl.WARN, r["why"]          # 178s > 内置 p50 157s
    assert "没有远端进度帧" in r["why"] and "轮询" in r["why"]

    stuck = ctl.design_stage_state(_design_screen([
        _dreq("POST", "/upload/image", 200, now - 11),
        _dreq("POST", "/upload/image", 200, now - 8),
        _dreq("POST", "/upload/image", 413, now - 5,
              extra={"responseBody": '{"error": "image too large"}'}, lvl="warn")], now))
    assert stuck["cur"] == "d1" and stuck["at"] is None, stuck["at"]
    assert stuck["level"] == ctl.ERR and "413" in stuck["why"], stuck["why"]
    assert "image too large" in stuck["why"]        # 上游原文照贴，不猜原因
    lines = ctl.design_stage_lines(stuck, 118)
    assert sum(1 for ln in lines if ln[:1] in "①②③④" and "等待" in ln) == 3, lines

    done = ([_dreq("POST", "/upload/image", 200, now - 766),
             _dreq("POST", "/prompt", 200, now - 759),
             _dreq("GET", "/history", 200, now - 752)] + _polls(now - 752, now - 700)
            + [_dreq("GET", "/view", 200, now - 459, extra={"durationMs": 3100}),
               _dreq("GET", "/view", 200, now - 451, extra={"durationMs": 3900})])
    idle = ctl.design_stage_state(_design_screen(done, now))
    assert idle["cur"] is None and idle["live"] is False
    assert "产物已回传（/view ×2" in idle["why"] and "入库与否只有 Design 侧知道" in idle["why"]
    assert not any(ln.strip().endswith("已交付") for ln in ctl.design_stage_lines(idle, 118)), "别替 Design 宣布交付"
    # ④ 用的是 /view 的 durationMs（真在传产物那几秒），不是「两路产物相隔多久」
    assert abs(idle["segs"]["d4"]["el"] - 7.0) < 1e-6, idle["segs"]["d4"]
    assert abs(idle["segs"]["d4"]["span"] - 8.0) < 1e-6, idle["segs"]["d4"]
    dep = [ln for ln in ctl.design_stage_lines(idle, 118, detail=True) if ln.startswith("依据")]
    assert dep and "/view t+5m" in dep[0], dep


def test_design_media_stage_pins_stage_one_with_measured_seconds():
    """H3 参考素材是反代自己 PUT 到实例的：客户端侧没有 /upload 可对，① 只能由 prompt.media
    的 ms 定边界（它是反代自己量的秒数，和 ④ 的 durationMs 同类），并按 sig 归到那次提交。"""
    now = time.time()
    base = [{"src": "design", "msg": "ws.open", "lvl": "info", "_t": now - 130,
             "data": {"upstream": DES_UP}},
            _dreq("POST", "/prompt", 200, now - 120,
                  extra={"prompt_id": "p-media", "sig": "sigM", "durationMs": 900}),
            _dreq("GET", "/history", 200, now - 110, extra={"prompt_id": "p-media"})]

    def media(sig: str) -> dict:
        return {"src": "design", "msg": "prompt.media", "lvl": "info", "_t": now - 127,
                "data": {"upstream": DES_UP, "uploaded": ["h3-x.png"], "existing": [],
                         "ms": 6294, "sig": sig, "client_id": "c1",
                         "refs": [{"ref": "h3-x.png", "bytes": 5326457, "head_ms": 341,
                                   "upload_ms": 5946, "action": "uploaded"}]}}

    st = ctl.design_stage_state(_design_screen([media("sigM")] + base, now))
    assert st["segs"]["d1"]["state"] == "done", st["segs"]["d1"]
    assert abs(st["segs"]["d1"]["el"] - 6.294) < 1e-6, st["segs"]["d1"]
    lines = ctl.design_stage_lines(st, 118)
    assert any(ln.startswith("①") and "6.3s" in ln and "素材×1" in ln for ln in lines), lines
    det = ctl.design_stage_lines(st, 118, detail=True)
    assert any("反代暂存素材" in ln and "实测 6.3s" in ln for ln in det), det

    # sig 属于别的提交 → 不认领这段暂存，退回原来的「边界未知」
    st2 = ctl.design_stage_state(_design_screen([media("other")] + base, now))
    assert st2["segs"]["d1"]["state"] == "hole", st2["segs"]["d1"]
    assert not any(ln.startswith("①") and "6.3s" in ln for ln in ctl.design_stage_lines(st2, 118))

    # 客户端自己传图（有 /upload）时仍以那条为准，不被暂存事件改写
    st3 = ctl.design_stage_state(_design_screen(
        [{"src": "design", "msg": "prompt.media", "lvl": "info", "_t": now - 127,
          "data": {"upstream": DES_UP, "ms": 6294, "sig": "sigM"}},
         _dreq("GET", "/object_info", 200, now - 130),
         _dreq("POST", "/upload/image", 200, now - 125),
         base[1], base[2]], now))
    assert st3["segs"]["d1"]["state"] == "done" and abs(st3["segs"]["d1"]["el"] - 5.0) < 1e-6, \
        st3["segs"]["d1"]
    assert any(ln.startswith("①") and "/upload×1" in ln and "6.3s" not in ln
               for ln in ctl.design_stage_lines(st3, 118)), ctl.design_stage_lines(st3, 118)


def test_design_rejected_prompt_ends_at_stage_two():
    """上游 4xx 拒了这次提交：② 是终点（画 ✗），③④ 不该画「进行中」——远端从没接过这张图。"""
    now = time.time()
    st = ctl.design_stage_state(_design_screen(
        [_dreq("POST", "/upload/image", 200, now - 40),
         _dreq("POST", "/prompt", 400, now - 30,
               extra={"responseBody": '{"error": {"type": "missing_node_type"}}'})], now))
    assert st["segs"]["d2"]["state"] == "fail", st["segs"]["d2"]
    assert abs(st["segs"]["d2"]["el"] - 10.0) < 1e-6, st["segs"]["d2"]
    assert st["segs"]["d3"]["state"] == "wait" and st["segs"]["d4"]["state"] == "wait", st["segs"]
    assert st["cur"] == "d2" and st["level"] == ctl.ERR, (st["cur"], st["level"], st["why"])
    assert any(ln.startswith("③") and "等待" in ln for ln in ctl.design_stage_lines(st, 118)), \
        ctl.design_stage_lines(st, 118)


def test_design_install_waits_for_bootout_and_verifies_the_job():
    """bootout 异步：退场窗口里 bootstrap 会被迟到的移除带走（真跑踩到过）。
    所以装载前等 job 真消失，装载后再确认它真在 launchd 里，被带走就重装。"""
    real_loaded, real_boot = ctl.launchd_loaded, ctl.launchd_bootstrap
    try:
        # 1) 等退场：前 2 次「还在」，第 3 次才消失 → 应该等到
        seq = [True, True, False]
        ctl.launchd_loaded = lambda label: (seq.pop(0) if seq else False, "note")
        assert ctl.design_wait_unloaded(2.0) is True
        # 2) 一直不走 → 超时返回 False（不无限等）
        ctl.launchd_loaded = lambda label: (True, "still there")
        assert ctl.design_wait_unloaded(0.3) is False

        # 3) bootstrap 回 0 但 job 立刻消失 → 重装，第 3 次才留住
        calls = {"boot": 0, "print": 0}

        def fake_boot(plist):
            calls["boot"] += 1
            return 0, ""

        def flaky_loaded(label):
            calls["print"] += 1
            # 每次 bootstrap 后的 settle 窗口里第一次问都答「不在」，第二次才「在」
            return (calls["boot"] >= 3 and calls["print"] % 2 == 0), "note"

        ctl.launchd_bootstrap, ctl.launchd_loaded = fake_boot, flaky_loaded
        bad = ctl.design_bootstrap_verified(attempts=3, settle=0.3)
        assert bad[0] == 0 and calls["boot"] == 3, (bad, calls)

        # 4) 一直留不住 → 明确失败，别报成功
        ctl.launchd_bootstrap = fake_boot
        ctl.launchd_loaded = lambda label: (False, "gone")
        calls["boot"] = 0
        bad = ctl.design_bootstrap_verified(attempts=2, settle=0.15)
        assert bad[0] != 0 and "反复" in bad[1], bad
    finally:
        ctl.launchd_loaded, ctl.launchd_bootstrap = real_loaded, real_boot


def test_backend_state_pid_is_a_record_not_the_live_pid():
    """backend-state.json 只在反代**启动时**写自己 pid：反代被 kill 没走 restore，或 prepare-state
    先写过，文件就留着上个 pid。现役判定必须以 pids 为准，别把这行当「谁在跑」。"""
    now = time.time()
    live = {"pids": [73129], "responding": True, "managed": True, "managedBy": "libtv-local-proxy",
            "pid": 73129, "base": "/tmp/u", "dataDir": "/tmp/d", "version": "0.1.15",
            "buildId": "b1", "routes": {"exists": False}}

    stale = dict(live, stateStale=True)
    lines = ctl.design_block(stale, 118)
    assert any("backend-state 记录值过期" in ln for ln in lines), lines
    fresh = dict(live, stateStale=False)
    assert not any("记录值过期" in ln for ln in ctl.design_block(fresh, 118))

    # 摘要里的判定本身：state pid 不在现役 pids 里才算过期
    real_pids, real_read, real_open, real_stats = (
        ctl.design_proxy_pids, ctl.design_proxy.read_json, ctl.port_open, ctl.design_stats)
    real_paths, real_svc, real_bundle = ctl.design_paths, ctl.design_service_info, ctl.design_bundle_state
    try:
        ctl.design_paths = lambda args: ("/tmp/d", "/tmp/i")
        ctl.design_service_info = lambda: {"installed": False, "loaded": False, "dir": "/tmp/s",
                                           "drift": [], "runtime_stale": [],
                                           "note": "未安装"}
        ctl.design_bundle_state = lambda *a, **k: {"drift": False, "bundle": "app", "note": ""}

        def status_text(state_pid: int) -> str:
            ctl.design_proxy_pids = lambda: [73129]
            ctl.port_open = lambda p: False
            ctl.design_stats = lambda p: None
            ctl.design_proxy.read_json = lambda path: (
                {"pid": state_pid, "port": 18188, "managedBy": "libtv-local-proxy"}
                if path.endswith("backend-state.json")
                else {"upstreams": [], "clients": {}, "prompts": {}, "names": {}})
            args = type("A", (), {"port": 18188, "json": False, "data_dir": "/tmp/d",
                                  "install_dir": "/tmp/i", "plugin_dir": ""})()
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                assert ctl.do_design_status(args) == 0
            return buf.getvalue()

        stale_text = status_text(21836)
        assert "现役 pid=73129" in stale_text, stale_text
        assert "文件记录 21836 已过期" in stale_text, stale_text
        assert "backend-state: pid=21836" not in stale_text, "过期 pid 不能当 pid 打出来"
        fresh_text = status_text(73129)
        assert "backend-state: pid=73129" in fresh_text and "已过期" not in fresh_text, fresh_text

        assert ctl.design_summary()["stateStale"] is False
        ctl.design_proxy.read_json = lambda path: (
            {"pid": 21836, "managedBy": "libtv-local-proxy"} if path.endswith("backend-state.json")
            else {"upstreams": [], "clients": {}, "prompts": {}, "names": {}})
        assert ctl.design_summary()["stateStale"] is True
    finally:
        (ctl.design_proxy_pids, ctl.design_proxy.read_json,
         ctl.port_open, ctl.design_stats) = real_pids, real_read, real_open, real_stats
        ctl.design_paths, ctl.design_service_info, ctl.design_bundle_state = (
            real_paths, real_svc, real_bundle)


def test_design_service_ready_wait_survives_launchd_throttle():
    """bootstrap 之后不能沿用「自己 spawn、15 s 必开」的判据：KeepAlive 退避正好 15 s，
    旧进程刚被 bootout 时新进程第一次 bind 会失败，launchd 在退避里不会自己再试。"""
    real = (ctl.port_open, ctl.launchd_loaded, ctl.launchd_kickstart, ctl.design_argv_check)
    try:
        ctl.design_argv_check = lambda p, d, u: 0

        # 20 s 才开端口：旧判据（15 s）会误判失败，新判据必须先补一次 kickstart 再成功
        clock = {"t": 0.0}
        kicks = []
        ctl.port_open = lambda p: clock["t"] >= 20.0
        ctl.launchd_loaded = lambda label: (True, "pid 123")
        ctl.launchd_kickstart = lambda label: kicks.append(label)
        rc = ctl.design_service_ready_check(
            18188, "/tmp/d", "/tmp/u", _now=lambda: clock["t"],
            _sleep=lambda s: clock.__setitem__("t", clock["t"] + s))
        assert rc == 0, rc
        assert kicks == [ctl.DESIGN_SERVICE_LABEL], kicks
        assert clock["t"] == 20.0, clock["t"]

        # 退避中 job 已经不在 launchd 里 → 不是慢，立刻失败（不干等到 45 s）
        clock = {"t": 0.0}
        ctl.port_open = lambda p: False
        ctl.launchd_loaded = lambda label: (False, "Could not find service")
        rc = ctl.design_service_ready_check(
            18188, "/tmp/d", "/tmp/u", _now=lambda: clock["t"],
            _sleep=lambda s: clock.__setitem__("t", clock["t"] + s))
        assert rc == 1 and clock["t"] <= ctl.DESIGN_KICK_AFTER + 1.0, (rc, clock["t"])

        # 一直不开端口（job 在）：等到 45 s 才判失败，别提前宣布
        clock = {"t": 0.0}
        ctl.launchd_loaded = lambda label: (True, "pid 123")
        rc = ctl.design_service_ready_check(
            18188, "/tmp/d", "/tmp/u", _now=lambda: clock["t"],
            _sleep=lambda s: clock.__setitem__("t", clock["t"] + s))
        assert rc == 1 and clock["t"] >= ctl.DESIGN_READY_TIMEOUT, (rc, clock["t"])
    finally:
        (ctl.port_open, ctl.launchd_loaded, ctl.launchd_kickstart,
         ctl.design_argv_check) = real


def test_etime_parsing_and_synced_but_not_reloaded_design_copy():
    """doctor 的 sha 比对看不见「副本已同步、进程没重载」：launchd 会一路跑旧代码还全绿。"""
    for text, want in (("01:32:22", 5542), ("12:34", 754), ("34", 34),
                       ("3-02:01:30", 266490), ("", None), ("garbage", None), ("1-2-3", None)):
        assert ctl._etime_secs(text) == want, (text, ctl._etime_secs(text))

    real_elapsed, real_files, real_dir = (
        ctl._proc_elapsed, ctl.DESIGN_SERVICE_FILES, ctl.DESIGN_SERVICE_DIR)
    try:
        ctl._proc_elapsed = lambda pid: 100                     # 进程 100 s 前起
        with tempfile.TemporaryDirectory() as d:
            ctl.DESIGN_SERVICE_FILES = {"design_proxy.py": os.path.join(d, "src.py")}
            ctl.DESIGN_SERVICE_DIR = d
            # 判据看的是**状态根副本**：工作区源文件更新（没部署）不该报 running-stale
            deployed = os.path.join(d, "design_proxy.py")
            open(deployed, "w").write("# copy\n")
            old = time.time() - 5000                             # 副本 5000 s 前部署
            os.utime(deployed, (old, old))
            open(os.path.join(d, "src.py"), "w").write("# source just edited\n")
            assert ctl.design_runtime_staleness(pids=[4321]) == [], "正常顺序下副本必须比进程旧"
            future = time.time() + 3600                          # 副本「改于」进程起始之后
            os.utime(deployed, (future, future))
            got = ctl.design_runtime_staleness(pids=[4321])
            assert got and "pid 4321" in got[0] and "重载未做" in got[0], got
    finally:
        ctl._proc_elapsed, ctl.DESIGN_SERVICE_FILES, ctl.DESIGN_SERVICE_DIR = (
            real_elapsed, real_files, real_dir)


def test_design_stage_columns_match_the_five_stage_screen():
    """列对齐是硬要求：条形起点与说明起点在两个屏之间必须同列（显示宽度，不是字符数）。"""
    now = time.time()
    dcols = []
    for st in (ctl.design_stage_state(_design_screen(_session(now, 178), now)),
               ctl.design_stage_state(_design_screen(_session(now, 20), now)),
               ctl.design_stage_state(_design_screen(
                   [_dreq("POST", "/prompt", 200, now - 40),
                    _dreq("GET", "/history", 200, now - 33)], now)),      # ① 边界未知
               ctl.design_stage_state(_design_screen(_session(now, 300) + [
                   _dreq("GET", "/view", 200, now - 60, extra={"durationMs": 4200})], now))):
        lines = ctl.design_stage_lines(st, 118)
        cols = _seg_cols(lines)
        assert len(cols) == 4 and len(set(cols)) == 1, (cols, lines)
        dcols.append(cols[0])
    # 没有任何一段走过的屏：一律 ░×12 + 等待，不自造第五种占位
    st0 = ctl.design_stage_state(_design_screen(
        [_dreq("POST", "/upload/image", 200, now - 4)], now))
    for ln in ctl.design_stage_lines(st0, 118):
        if ln[:1] in "②③④" and any(c in ln for c in "█░▓"):
            assert "░" * 12 in ln and "等待" in ln, ln
    assert any("还没开始（没有提交" in ln for ln in ctl.design_stage_lines(st0, 118)), st0["why"]
    # 与 LibTV 五段屏同列
    run42 = _row(42, now - 100, None, phase="running", terminalReason=None)
    scr = _stage_screen([run42] + _cohort(4, now - 160), _live_evs(now - 100), now,
                        running=[run42])
    fcols = _seg_cols(ctl.stage_lines(ctl.stage_state(scr), 118))
    assert len(set(fcols)) == 1 and len(fcols) == 5, fcols
    assert all(c == fcols[0] for c in dcols), (dcols, fcols)


def test_design_stage_session_anchor_ignores_browsing_and_old_failures():
    """① 的起点沿 /upload 与 /object_info 串链：浏览页面的静态请求不能算成素材时间，
    上一轮的 4xx 也不能把这次永远染红。"""
    now = time.time()
    evs = ([_dreq("GET", "/", 200, now - 3000), _dreq("GET", "/assets/app.js", 200, now - 2999),
            _dreq("GET", "/system_stats", 200, now - 1500)] + _session(now, 60)
           + [_dreq("POST", "/prompt", 400, now - 2400, up="10.203.3.52:8000")])
    st = ctl.design_stage_state(_design_screen(evs, now))
    assert st["cur"] == "d3" and st["level"] == ctl.OK, (st["cur"], st["why"])
    assert st["segs"]["d1"]["el"] <= 5.0, st["segs"]["d1"]      # 不是 50 分钟的「素材」
    assert st["up"] == DES_UP and all(
        (e.get("_t") or 0) >= st["t0"] for e in st["fails"]), "失败码越界进了这次会话"


def test_design_stage_without_proxy_or_without_attempt():
    """反代不健康 / 窗口里没提交：四段一律灰，但要说清下一步，别画一排 0 秒假装在看。"""
    now = time.time()
    st = ctl.design_stage_state(_design_screen(
        [], now, design={"responding": False, "managed": False},
        checks=[{"name": "Design 反代 :18188", "level": ctl.ERR, "detail": "bind_failed 地址被占"}]))
    lines = ctl.design_stage_lines(st, 118)
    assert lines[0].startswith("反代健康  ✗") and "先修反代" in st["why"], lines[0]
    assert st["level"] == ctl.ERR
    assert lines[1].count("░" * 12) == 4, lines[1]
    j = ctl.design_stage_json(st)
    assert j["unreachable"] and j["budget_source"] == "builtin" and j["segs"] == {}

    none = ctl.design_stage_state(_design_screen(
        [_dreq("GET", "/system_stats", 200, now - 5)], now))
    assert none["att"] is None and none["level"] == ctl.INFO
    assert "没有正在跟的这次" in none["why"]
    assert "░" * 12 in "\n".join(ctl.design_stage_lines(none, 118))
    # 反代活着但归属不是我方的行（doctor 的 WARN）也必须落在那盏灯上
    other = ctl.design_stage_state(_design_screen(
        [], now, design={"responding": True, "managed": False, "managedBy": "official"},
        checks=[{"name": "Design 归属", "level": ctl.WARN, "detail": "managedBy=official"}]))
    assert other["health_level"] == ctl.WARN and "不是我方" in other["health"], other["health"]


def _dfr(msg: str, t: float, data: dict, lvl: str = "info") -> dict:
    """[帧]：design_proxy 在浏览器那条 WS 上顺路读到的远端帧（src=design，没有 attempt sid）。"""
    return {"src": "design", "msg": msg, "lvl": lvl, "_t": t, "data": dict(data)}


def test_design_stage_frames_replace_the_view_guess():
    """[帧]：有远端收线帧就别再拿首个 /view 当 ③ 的终点；别人 job 的帧不算我们的进度。"""
    now = time.time()
    sig = "ab12cd34ef56ab78"
    evs = ([_dreq("POST", "/upload/image", 200, now - 126),
            _dreq("POST", "/prompt", 200, now - 120, extra={"prompt_id": "p1", "sig": sig}),
            _dreq("GET", "/history", 200, now - 112)] + _polls(now - 112, now - 2)
           + [_dfr("remote.executing", now - 118,
                   {"node": "12", "prompt_id": "p1", "via": "design-tunnel"}),
              _dfr("remote.progress", now - 100,
                   {"value": 3, "max": 20, "node": "12", "prompt_id": "p1"}),
              # 同一条流上别人 job 的进度：prompt_id 对不上 → 不许混进这次的采样
              _dfr("remote.progress", now - 95, {"value": 9, "max": 10, "prompt_id": "other"}),
              _dfr("remote.status", now - 90, {"queue_remaining": 2, "via": "design-tunnel"}),
              _ev("design", "generation.finish", now - 30, None,
                  {"promptId": "p1", "phase": "executed", "remote_s": 90.0, "sig": sig,
                   "samples": [3, 20], "node": "12"}),
              _dreq("GET", "/view", 200, now - 20, extra={"durationMs": 3100})])
    st = ctl.design_stage_state(_design_screen(evs, now))
    assert st["att"]["prompt_id"] == "p1" and st["att"]["sig"] == sig, st["att"]
    assert abs(st["done_at"] - (now - 30)) < 1e-6, st["done_at"]
    # 3 帧 = 执行 + 我们那帧采样 + 队列（status 不带 prompt_id，见 _mine）；other 那帧被剔掉
    assert st["frames"] == 3 and st["rsamp"] == (3, 20) and st["rnode"] == "12", st["frames"]
    assert st["rqr"] == 2, st["rqr"]
    assert abs(st["segs"]["d3"]["el"] - 90.0) < 1.0, st["segs"]["d3"]   # 收线帧，不是 /view
    det = ctl.design_stage_lines(st, 118, detail=True)
    assert any("远端帧 ×3" in ln and "采样 3/20 @ 12" in ln for ln in det), det
    assert any("收线帧" in ln and "远端收线" in ln for ln in det), det
    assert not any("缺的" in ln for ln in det), "帧与台账都在，就别再挂那条「没有帧」的提醒"


def test_design_stage_frames_from_the_probe_still_count():
    """[帧] 有两条只读源：浏览器那条 WS 断了（Design 换页），探针那条还在推帧。

    观察层不认源只认归属（prompt_id）——否则 ③ 会退回「只有轮询」那句，
    明明有采样却说不知道算到哪一步。真 progress 帧不带节点名 → 措辞也不能留半截「@ 」。"""
    now = time.time()
    sig = "55aa55aa55aa55aa"
    evs = ([_dreq("POST", "/prompt", 200, now - 90, extra={"prompt_id": "p4", "sig": sig}),
            _dreq("GET", "/history", 200, now - 85)] + _polls(now - 85, now - 2)
           + [_ev("design", "ws.closed", now - 80, None, {"client": "c1"}),
              _dfr("remote.executing", now - 62, {"node": "9", "prompt_id": "p4",
                                                  "via": "design-probe"}),
              _dfr("remote.progress", now - 60, {"value": 11, "max": 20, "prompt_id": "p4",
                                                 "via": "design-probe"}),
              _dfr("remote.status", now - 58, {"queue_remaining": 0, "via": "design-probe"})])
    st = ctl.design_stage_state(_design_screen(evs, now))
    assert st["cur"] == "d3" and st["frames"] == 3, (st["cur"], st["frames"])
    assert st["rsamp"] == (11, 20) and st["rnode"] == "", st["rsamp"]
    assert "远端在跑（采样 11/20）" in st["why"], st["why"]
    det = ctl.design_stage_lines(st, 118, detail=True)
    assert any("远端帧 ×3" in ln for ln in det), det
    assert not any("11/20 @" in ln for ln in det), det   # 没节点就别留半截「@ 」


def test_design_stage_cohort_budget_needs_three_runs():
    """[账]：同签名历史满 3 次才换实测 p50/p90；两条不算分布，继续用内置经验。"""
    now = time.time()
    sig = "ff00ee11dd22cc33"

    def scr(ledger):
        return _design_screen(
            [_dreq("GET", "/object_info", 200, now - 104),
             _dreq("POST", "/upload/image", 200, now - 103),
             _dreq("POST", "/prompt", 200, now - 100, extra={"prompt_id": "p2", "sig": sig}),
             _dreq("GET", "/history", 200, now - 96)]
            + _polls(now - 96, now - 2) + ledger, now)

    rows = [_ev("design", "generation.finish", now - 400 + i * 30, None,
                {"promptId": f"old{i}", "phase": "executed", "remote_s": v, "sig": sig})
            for i, v in enumerate((60.0, 70.0, 95.0))]
    st = ctl.design_stage_state(scr(rows))
    assert st["cur"] == "d3" and st["budget_source"] == "cohort", (st["cur"], st["budget_source"])
    assert st["cohort_n"] == 3 and st["exp"]["d3"] == (70.0, 95.0), st["exp"]
    assert "同类实测" in st["why"], st["why"]
    lines = ctl.design_stage_lines(st, 118)
    assert any("同类实测 p50" in ln and "n=3" in ln for ln in lines), lines
    cols = _seg_cols(lines)
    assert len(cols) == 4 and len(set(cols)) == 1, (cols, lines)
    # 别人的签名不许污染这次的经验
    other = [_ev("design", "generation.finish", now - 300, None,
                 {"promptId": "x", "phase": "executed", "remote_s": 5.0, "sig": "0000000000000000"})]
    assert ctl.design_stage_state(scr(rows[:2] + other))["budget_source"] == "builtin"
    assert ctl.design_stage_state(scr(rows[:2]))["cohort_n"] == 2


def test_design_stage_remote_error_is_err_not_a_slow_run():
    """远端把这张图判死了：ERR 要说「谁在哪一步报的」，不能拿「在跑」糊过去。"""
    now = time.time()
    sig = "1122334455667788"
    evs = ([_dreq("POST", "/prompt", 200, now - 60, extra={"prompt_id": "p3", "sig": sig}),
            _dreq("GET", "/history", 200, now - 55)] + _polls(now - 55, now - 2)
           + [_dfr("remote.error", now - 20,
                   {"node_id": "12", "node_type": "KSampler", "exception_type": "OutOfMemory",
                    "prompt_id": "p3", "via": "design-tunnel"}, "warn")])
    st = ctl.design_stage_state(_design_screen(evs, now))
    assert st["level"] == ctl.ERR and st["rerr"] is not None, (st["level"], st["why"])
    assert "KSampler" in st["why"] and "OutOfMemory" in st["why"], st["why"]
    # 台账里那条 error 收线行同样是失败证据（帧已经断了的情况也能判红）
    fin = ctl.design_stage_state(_design_screen(
        evs[:1] + [_ev("design", "generation.finish", now - 18, None,
                       {"promptId": "p3", "phase": "error", "remote_s": 42.0, "sig": sig,
                        "err": "OutOfMemory"})], now))
    assert fin["level"] == ctl.ERR and "远端报错" in fin["why"], fin["why"]


def test_design_gateway_preprompt_failure_replaces_an_old_prompt():
    """gateway 的 60 s 前端初始化超时没有 POST /prompt：也要显示最新任务，不能被旧成功顶掉。"""
    now = time.time()
    d = tmpdir("gateway_logs")
    path = os.path.join(d, "gateway-2026-12-31.log")
    task, sid = "tsk_test_preprompt", "tsk_test_preprompt:generate:0:1"

    def diag(stage: str, t: float, **extra) -> str:
        data = {"schema": 1, "stage": stage, "task_id": task, "submission_id": sid,
                "capability_id": "generate_image:local:minimax-h3-image-t2i", **extra}
        msg = "[generation-diagnostic] " + json.dumps(data, ensure_ascii=False)
        return json.dumps({"level": "info", "msg": msg, "timestamp": stamp(t)},
                          ensure_ascii=False) + "\n"

    body = "".join([
        diag("provider.submit.begin", now - 400),
        diag("comfy.compile.begin", now - 399, elapsed_ms=1254),
        diag("comfy.failed", now - 339, phase="compile.begin", elapsed_ms=61807,
             code="LOCAL_MODEL_PREPARATION_FAILED", message={"length": 15}),
        diag("provider.submit.end", now - 339, outcome="rejected",
             code="LOCAL_MODEL_PREPARATION_FAILED"),
        json.dumps({"level": "warn", "timestamp": stamp(now - 339),
                    "msg": f"[task] failed id={task} code=LOCAL_MODEL_PREPARATION_FAILED "
                           "retries=0: ComfyUI 前端初始化超时"}, ensure_ascii=False) + "\n",
        # 无关任务与普通 gateway HTTP 行都不能混入
        json.dumps({"level": "info", "timestamp": stamp(now - 338),
                    "msg": "[generation-diagnostic] " + json.dumps(
                        {"stage": "comfy.failed", "task_id": "tsk_other"})}) + "\n",
        json.dumps({"level": "info", "timestamp": stamp(now - 338),
                    "msg": "<- GET /api/v3/tasks/whatever 1ms"}) + "\n"])
    write(path, body)
    with fake(GATEWAY_LOGS=d):
        files = ctl.sources(["gateway"])["gateway"]
        gw_evs = ctl.parse_events(files, 0.0)
    assert [e["msg"] for e in gw_evs].count("gateway.task.failed") == 1, gw_evs
    assert len(gw_evs) == 6, "只保留诊断/失败行，普通 gateway HTTP 不进缓存"

    old = [_dreq("POST", "/prompt", 200, now - 7200, extra={"prompt_id": "p-old"}),
           _dreq("GET", "/history", 200, now - 7190)]
    scr = _design_screen(old, now)
    scr["design_gw_evs"] = gw_evs
    st = ctl.design_stage_state(scr)
    assert st["cur"] == "d2" and st["level"] == ctl.ERR, (st["cur"], st["why"])
    assert st["gateway"]["task_id"] == task and st["gateway"]["code"] == \
        "LOCAL_MODEL_PREPARATION_FAILED", st["gateway"]
    assert st["segs"]["d2"]["state"] == "fail" and st["segs"]["d3"]["state"] == "wait"
    assert 60 < st["total"] < 62, st["total"]
    assert "ComfyUI 前端初始化超时" in st["why"] and "没有 POST /prompt" in st["why"], st["why"]
    lines = ctl.design_stage_lines(st, 118, detail=True)
    assert any(task in ln and "未到 POST /prompt" in ln for ln in lines), lines
    assert any("comfy.compile.begin" in ln and "gateway 诊断" in ln for ln in lines), lines
    cols = _seg_cols(lines)
    assert len(cols) == 4 and len(set(cols)) == 1, (cols, lines)
    j = ctl.design_stage_json(st)
    assert j["preflight"] is True and j["task_id"] == task
    assert j["gateway"]["message"] == "ComfyUI 前端初始化超时"

    # 只有 begin/compile、还没有终态：同一位置显示进行中，不伪造失败。
    active = [e for e in gw_evs if (e.get("_t") or 0) <= now - 399]
    scr_active = _design_screen(old, now)
    scr_active["design_gw_evs"] = active
    running = ctl.design_stage_state(scr_active)
    assert running["live"] is True and running["segs"]["d2"]["state"] == "cur"
    assert "尚未 POST /prompt" in running["why"]

    # 更新的 proxy /prompt 属于后续任务：proxy 四段优先，别让旧 gateway 失败盖住它。
    newer = old + [_dreq("POST", "/prompt", 200, now - 100, extra={"prompt_id": "p-new"}),
                   _dreq("GET", "/history", 200, now - 95)]
    scr_new = _design_screen(newer, now)
    scr_new["design_gw_evs"] = gw_evs
    newer_st = ctl.design_stage_state(scr_new)
    assert not newer_st.get("gateway") and newer_st["att"]["prompt_id"] == "p-new"

    # submit.end 的 outcome 才区分「已交出」与「另一种失败」，不能只看有没有 end 行。
    begin_ev = next(e for e in gw_evs if e["msg"] == "gateway.provider.submit.begin")
    end_ev = next(e for e in gw_evs if e["msg"] == "gateway.provider.submit.end")
    accepted = dict(end_ev, data={**end_ev["data"], "outcome": "accepted"})
    assert ctl.design_gateway_attempt([begin_ev, accepted])["reached_prompt"] is True
    failed_end = dict(end_ev, data={**end_ev["data"], "outcome": "failed"})
    failed_attempt = ctl.design_gateway_attempt([begin_ev, failed_end])
    assert failed_attempt["reached_prompt"] is False and failed_attempt["end_at"] == end_ev["_t"]


def test_design_gateway_only_task_never_steals_an_older_prompt():
    """反代没有这次 POST /prompt（素材暂存就超时）：主角只能是这个 gateway 任务。
    回退成「窗口里最近一次 /prompt」会把两小时前的失败画成「正在跟的这次 · 已用 150m」，
    而那条无 prompt_id、无 upstream 的 upstream.error 也不许挂到早已收线的旧任务上。"""
    now = time.time()
    task, sid = "tsk_media_timeout", "tsk_media_timeout:generate:0:1"

    def gw(stage: str, t: float, **extra) -> dict:
        data = {"task_id": task, "submission_id": sid,
                "capability_id": "generate_image:local:minimax-h3-image-edit", **extra}
        return {"src": "gateway", "msg": f"gateway.{stage}", "_t": t, "data": data}

    gw_evs = [
        gw("provider.submit.begin", now - 60),
        gw("comfy.compile.begin", now - 55),
        gw("comfy.submit.begin", now - 25),
        gw("comfy.failed", now - 2, phase="submit.begin", code="PROVIDER_OUTCOME_UNKNOWN"),
        gw("provider.submit.end", now - 2, outcome="rejected", code="PROVIDER_OUTCOME_UNKNOWN"),
        gw("task.failed", now - 2, code="PROVIDER_OUTCOME_UNKNOWN",
           message="Unexpected token '<', \"<!DOCTYPE \"... is not valid JSON"),
    ]
    old = ([_dreq("POST", "/prompt", 400, now - 7200, extra={"prompt_id": "p-old"}),
            _dreq("GET", "/history", 200, now - 7190)]
           + [{"src": "design", "msg": "upstream.error", "lvl": "error", "_t": now - 1,
               "data": {"path": "/prompt", "err": "timed out"}}])

    scr = _design_screen(old, now)
    scr["design_gw_evs"] = gw_evs
    st = ctl.design_stage_state(scr)
    assert st["task_key"] == f"gw:{sid}" and st["gateway"]["task_id"] == task, st["task_key"]
    assert st["gateway"]["reached_prompt"] is True
    assert st["at"] is None, "不能把两小时前那次提交当这次的锚点"
    assert st["segs"]["d3"]["state"] == "hole", st["segs"]["d3"]
    assert st["level"] == ctl.ERR and st["segs"]["d2"]["state"] == "fail"
    assert "gateway submit" in st["why"] and "18188 没有这次 POST /prompt" in st["why"], st["why"]
    assert "not valid JSON" in st["why"], st["why"]      # gateway 原文照贴，不猜原因
    assert st["gateway"]["code"] == "PROVIDER_OUTCOME_UNKNOWN", st["gateway"]
    det = ctl.design_stage_lines(st, 118, detail=True)
    assert any("18188 无这次 /prompt 记录" in ln for ln in det), det
    assert any("③ 边界未知" in ln for ln in det), det

    # 旧任务自己：那条孤儿 upstream.error（无 id 无 upstream）不归它，也不许复活成 running
    scr_old = _design_screen(old, now)
    scr_old["design_select"] = "p-old"
    old_st = ctl.design_stage_state(scr_old)
    assert old_st["prompt_id"] == "p-old" and old_st["live"] is False, old_st["live"]
    assert not [e for e in old_st["fails"] if e.get("msg") == "upstream.error"], old_st["fails"]


def test_design_concurrent_tasks_are_independent_and_selectable():
    """同卡重叠的两个 prompt：上传/history/错误/view 各归各的，选择旧任务不会被新任务顶掉。"""
    now = time.time()
    pa, pb = "pid-a-concurrent", "pid-b-concurrent"
    ta, tb = "tsk_a_concurrent", "tsk_b_concurrent"

    def gw(stage: str, t: float, task: str, pid: str = "", outcome: str = "",
           code: str = "") -> dict:
        data = {"stage": stage, "task_id": task, "submission_id": task + ":0:1",
                "provider_task_id": pid or None, "outcome": outcome or None, "code": code or None}
        return {"src": "gateway", "msg": f"gateway.{stage}", "_t": t, "data": data}

    prompt_a = _dreq("POST", "/prompt", 200, now - 390,
                     extra={"prompt_id": pa, "sig": "sig-a"})
    prompt_b = _dreq("POST", "/prompt", 200, now - 369,
                     extra={"prompt_id": pb, "sig": "sig-b"})
    view_b = _dreq("GET", "/view?filename=b.png", 200, now - 310,
                   extra={"prompt_id": pb, "durationMs": 1200})
    evs = [
        _dreq("POST", "/upload/image", 200, now - 395),
        prompt_a,
        _dreq("GET", f"/history/{pa}", 200, now - 380),
        _dreq("GET", "/history", 200, now - 379),       # 同卡并发时裸 history 不可归属
        _dreq("POST", "/upload/image", 200, now - 375),
        prompt_b,
        _dreq("GET", f"/history/{pb}", 200, now - 350),
        _dreq("GET", f"/history/{pb}", 500, now - 330,
              extra={"prompt_id": pb, "message": "belongs to B"}),
        view_b,
        _dreq("GET", "/view?filename=unknown.png", 200, now - 305),  # 旧日志无 prompt_id
    ]
    gw_evs = [
        gw("provider.submit.begin", now - 400, ta),
        gw("provider.submit.end", now - 389, ta, pa, "accepted"),
        gw("provider.status", now - 340, ta, pa, "failed", "PROVIDER_FAILED"),
        gw("provider.submit.begin", now - 380, tb),
        gw("provider.submit.end", now - 368, tb, pb, "accepted"),
        gw("provider.status", now - 320, tb, pb, "computed"),
    ]
    scr = _design_screen(evs, now)
    scr["design_gw_evs"] = gw_evs
    latest = ctl.design_stage_state(scr)
    assert latest["prompt_id"] == pb and latest["task_id"] == tb, latest["task_key"]
    assert len(latest["tasks"]) == 2
    assert latest["att"]["uploads"] == 1 and latest["polls"] == 1
    assert latest["views"] == 1, "只有带 B prompt_id 的 view 能算 B；无 id 的不能猜"
    assert latest["done_at"] == now - 320
    assert latest["segs"]["d4"]["state"] == "done"

    scr_a = _design_screen(evs, now)
    scr_a["design_gw_evs"] = gw_evs
    scr_a["design_select"] = ta
    a = ctl.design_stage_state(scr_a)
    assert a["prompt_id"] == pa and a["task_id"] == ta
    assert a["att"]["uploads"] == 1 and a["polls"] == 1 and a["views"] == 0
    assert a["level"] == ctl.ERR and a["key"] == "d3", (a["key"], a["why"])
    assert "PROVIDER_FAILED" in a["why"] and "belongs to B" not in a["why"]
    assert a["segs"]["d4"]["state"] == "wait"
    assert a["total"] and 48 < a["total"] < 58, a["total"]
    assert a["tasks"][1]["selected"] and a["tasks"][0]["task_id"] == tb
    lines = ctl.design_stage_lines(a, 118)
    assert any("任务 2/2" in ln and "[ / ]" in ln for ln in lines), lines
    assert any("prompt " + pa[:8] in ln for ln in lines)
    j = ctl.design_stage_json(a)
    assert j["task_id"] == ta and len(j["tasks"]) == 2 and j["preflight"] is False

    # 新 proxy 还没给 view 打 pid 时，同卡重叠期间所有无 id view 都只能标 unknown。
    view_b["data"].pop("prompt_id")
    scr_unknown = _design_screen(evs, now)
    scr_unknown["design_gw_evs"] = gw_evs
    unknown = ctl.design_stage_state(scr_unknown)
    assert unknown["views"] == 0 and unknown["views_ambiguous"] is True
    assert unknown["segs"]["d4"]["state"] == "hole"
    assert "无法把产物唯一归属" in unknown["why"], unknown["why"]


def test_design_older_task_stops_before_the_next_prompt():
    """即使两次提交相隔很久，旧任务也不能把下一次提交后的聚合轮询、view 或错误算进来。"""
    now = time.time()
    p1, p2 = "pid-old-session", "pid-new-session"
    evs = [
        _dreq("POST", "/prompt", 200, now - 1000, extra={"prompt_id": p1}),
        _dreq("GET", "/history", 200, now - 900),
        _dreq("GET", "/view?filename=old.png", 200, now - 850),
        _dreq("POST", "/prompt", 200, now - 500, extra={"prompt_id": p2}),
        _dreq("GET", "/history", 200, now - 450),
        _dreq("GET", "/view?filename=new.png", 200, now - 400),
        {"src": "design", "msg": "upstream.error", "lvl": "error", "_t": now - 350,
         "data": {"path": "/api/view", "err": "late B failure", "upstream": DES_UP}},
    ]
    scr = _design_screen(evs, now)
    scr["design_select"] = p1
    old = ctl.design_stage_state(scr)
    assert old["prompt_id"] == p1 and old["polls"] == 1 and old["views"] == 1
    assert old["level"] == ctl.OK, old["why"]
    new = ctl.design_stage_state(_design_screen(evs, now))
    assert new["prompt_id"] == p2 and new["polls"] == 1 and new["views"] == 1
    assert new["level"] == ctl.ERR and "late B failure" in new["why"]


def test_design_queue_fanout_error_never_stains_a_generation():
    """GET /queue 是 gateway 的多实例聚合活性检查，不是生成链路的一环：fanout 里某一台
    抖动超时就记一条无 upstream/prompt_id 的 upstream.error（01-02 真跑实测，走 8001 的
    Music 3 全程成功却被它染成 ERR）。它不属于任何一次提交，一律不归；
    带 upstream 的生成链路 upstream.error 仍照旧归属（同一测试里对照）。"""
    now = time.time()
    pid = "pid-music3-ok"
    evs = [
        _dreq("POST", "/prompt", 200, now - 120, extra={"prompt_id": pid, "sig": "sig-m3"}),
        _dreq("GET", f"/history/{pid}", 200, now - 115),
        # 真跑现场：提交后 32 s，gateway 每 ~2.5 s 打 /queue，8000 抖动 10 s 超时
        {"src": "design", "msg": "upstream.error", "lvl": "error", "_t": now - 88,
         "data": {"path": "/queue", "err": "121.17.49.99:8000: timeout: timed out"}},
        _dreq("GET", "/view?filename=m3.wav&subfolder=&type=output", 200, now - 9,
              extra={"prompt_id": pid, "durationMs": 926}),
        # 对照：带 upstream 的同 msg 错误仍是生成链路证据，必须归到这次
        {"src": "design", "msg": "upstream.error", "lvl": "error", "_t": now - 8,
         "data": {"path": "/view", "err": "connection reset", "upstream": DES_UP}},
    ]
    st = ctl.design_stage_state(_design_screen(evs, now))
    assert st["prompt_id"] == pid and st["views"] == 1
    assert not [e for e in st["fails"] if (e.get("data") or {}).get("path") == "/queue"], \
        "/queue fanout 的 upstream.error 被归到了这次"
    assert st["level"] == ctl.ERR and "connection reset" in st["why"], st["why"]

    # 同一条 /queue 错误出现在任务窗口外也一样不归；去掉对照错误后就是干净的 OK
    # （/view 距今 < DSEG_LIVE → live 分支说「仍在轮询」，也是 OK）
    st_ok = ctl.design_stage_state(
        _design_screen([e for e in evs if e.get("msg") != "upstream.error"], now))
    assert st_ok["level"] == ctl.OK and "已回传" in st_ok["why"], st_ok["why"]
    assert not [e for e in st_ok["fails"] if (e.get("data") or {}).get("path") == "/queue"]


def test_render_design_view_shows_four_stages():
    """Design 那一屏的主角换成四段（不是 LibTV 五段），反代明细退到明细页（d）。"""
    now = time.time()
    s = view([ck("Design 归属", ctl.OK, "managedBy=libtv-local-proxy")], want=("design",))
    s["status"]["design"] = {"responding": True, "managed": True, "managedBy": "libtv-local-proxy",
                             "pids": [81024], "version": "0.9.2",
                             "routes": {"exists": True, "savedAt": now * 1000, "clients": 1,
                                        "prompts": 1, "files": 1, "names": 0}}
    s["design_evs"] = _session(now, 178)
    main = ctl.render(s, 100, 0)
    assert sum(1 for ln in main if ln[:1] in "①②③④"
               and any(c in ln for c in "█░▓")) == 4, main
    assert not any("⑤ 交付入库" in ln for ln in main), "Design 屏不该画 LibTV 的五段"
    assert any("反代健康" in ln for ln in main), main
    assert not any("Design 通路（独立产品线" in ln for ln in main), "归属明细退到 d 页"
    det = ctl.render(s, 100, page="health")
    assert any("Design 通路（独立产品线" in ln for ln in det), det
    assert not any("通路 1 台账" in ln for ln in det), "LibTV 台账不混进 Design 明细页"
    assert sum(1 for ln in det if "体检全部判定" in ln) == 1, det


def test_design_events_reach_the_screen():
    """screen(want=("design",)) 必须把四段的证据装进 design_evs，且吃全量（不只 --since 窗口）。"""
    now = time.time()
    d = tmpdir("design_logs")
    body = "".join(json.dumps({"ts": stamp(t), "src": "design", "lvl": "info", "msg": m,
                               "seq": i, "pid": 7, "data": data}, ensure_ascii=False) + "\n"
                   for i, (m, t, data) in enumerate([
                       ("http.request", now - 4000, {"method": "POST", "path": "/prompt",
                                                     "status": 200, "upstream": DES_UP}),
                       ("http.request", now - 260, {"method": "POST", "path": "/upload/image",
                                                    "status": 200, "upstream": DES_UP}),
                       ("http.request", now - 255, {"method": "POST", "path": "/prompt",
                                                    "status": 200, "upstream": DES_UP}),
                       ("http.request", now - 247, {"method": "GET", "path": "/history",
                                                    "status": 200, "upstream": DES_UP})]))
    write(os.path.join(d, "design-proxy.jsonl"), body)
    canned = {"procs": {}, "bundles": [], "ports": {}, "attempts": [], "comfy_jobs": {},
              "logs": {}, "upstreams": [],
              "design": {"responding": True, "managed": True, "managedBy": "libtv-local-proxy",
                         "pids": [7], "version": "0.9.2", "routes": {"exists": False}}}
    with fake(source_glob=lambda name: (os.path.join(d, "design-proxy.jsonl") if name == "design"
                                        else ctl.SRC_PATTERNS[name]),
              doctor_cached=lambda ttl, force=False: ([ck("远端 8000", ctl.OK)],
                                                      {"upstreams": [], "recent": [],
                                                       "running": [], "bundles": []}, 1.0),
              status=lambda ups=None, bs=None, attempts=None: canned):
        s = ctl.screen(since="2m", want=("design",), ev_max=5, level="", noise=False,
                       health_ttl=10.0, force_health=False)
    assert len(s["design_evs"]) == 4, [e["data"] for e in s["design_evs"]]
    st = ctl.design_stage_state(s)
    assert st["cur"] == "d3" and st["segs"]["d2"]["state"] == "done", (st["cur"], st["segs"])
    # 起点是这次会话的上传，不是 66 分钟前那次提交：① 没有前置上传 → 边界未知（hole）
    assert st["segs"]["d1"]["state"] == "hole", st["segs"]["d1"]
    assert 200 < st["total"] < 300, st["total"]


def test_vendor_baseline_is_pinned_known_good_not_must_equal_installed():
    """vendor 1.1.23 领先 /Applications 1.1.22 是刻意钉住 known-good，不是 ERR。

    旧判据拿 vendor 比已安装原版并在不等时报 ERR，会把「vendor 领先」当成「vendor 过期」，
    诱导把已验证基线覆成未验证版本；漂移只认 verify_patch 锚点。
    """
    row = ctl._vendor_baseline_row("f9c70bdd3fa629890476fd9ecf6ad765d5380b5c3bde96688a761eb6bbf661a7",
                                   "c86f466a4eb0a8c39c88e96b2be08bd216f1e16b351f91c74fcf23a9d26a33e6")
    assert row["level"] == ctl.INFO, row
    assert "1.1.23" in row["detail"] and "1.1.22" in row["detail"], row
    assert "锚点" in row["hint"] and "盲覆" in row["hint"], row
    same = ctl._vendor_baseline_row("abc123", "abc123")
    assert same["level"] == ctl.OK and same["detail"] == "abc123", same
    missing = ctl._vendor_baseline_row(None, "abc123")
    assert missing["level"] == ctl.WARN, missing


def test_tail_filters_apply_to_follow_lines():
    """--follow 与初始批次共用 _tail_match：scope/level/grep/attempt 一个都不能漏。"""
    import types
    base = {"lvl": "warn", "scope": "sampling", "msg": "progress",
            "data": {"attemptId": "a42", "detail": "waiting"}}
    args = types.SimpleNamespace(scope="sampling", level="warn",
                                 grep="waiting", attempt="a42")
    assert ctl._tail_match(base, args) is True
    for k, v in (("lvl", "info"), ("scope", "queue")):
        assert ctl._tail_match(dict(base, **{k: v}), args) is False, k
    assert ctl._tail_match(dict(base, scope="queue", msg="other"), args) is False, "msg/scope 组合漏滤"
    assert ctl._tail_match(dict(base, data={"attemptId": "a43", "detail": "waiting"}), args) is False, "attempt 漏滤"


def test_explain_proxy_liveness_is_current_not_window_only():
    """proxy 常驻数小时时 --since 窗内没有 listen，不能误报「转发器没起」；
    历史 upstream.unreachable 按当前三口可达性分级，不能把旧抖动当现场故障。"""
    import contextlib
    import io
    import types
    old = {k: getattr(ctl, k) for k in
           ("sources", "parse_events", "task_rows", "port_open", "upstream_cluster", "system_stats")}
    evs = [{"ts": "2027-01-02T11:54:01Z", "src": "proxy", "lvl": "warn",
            "msg": "upstream.unreachable", "data": {"upstream": "1.2.3.4:8000", "err": "timed out"}}]
    ctl.sources = lambda kinds: {k: [] for k in kinds}
    ctl.parse_events = lambda files, since: [] if since == "" else list(evs)
    ctl.task_rows = lambda limit=40: []
    ctl.port_open = lambda p, *a, **k: True
    ctl.upstream_cluster = lambda: [("1.2.3.4", 8000), ("1.2.3.4", 8001), ("1.2.3.4", 8002)]
    args = types.SimpleNamespace(since="6h", json=True)
    try:
        ctl.system_stats = lambda h, p, timeout=4.0: {"host": h, "port": p, "up": True}
        # do_explain 直接 print(json)，捕获 stdout 再解析
        with contextlib.redirect_stdout(buf := io.StringIO()):
            ctl.do_explain(args)
        rows = json.loads(buf.getvalue())
        assert not any("转发器没起" in r["claim"] for r in rows), rows
        assert any(r["level"] == ctl.OK and "现判" in r["claim"] for r in rows), rows
        assert any(r["level"] == ctl.WARN and "历史瞬时抖动" in r["claim"] for r in rows), rows
        assert not any(r["level"] == ctl.ERR and "远端不通" in r["claim"] for r in rows), rows

        # 现在真有口不通 → 仍要报 ERR，并点名不可达端点
        ctl.system_stats = lambda h, p, timeout=4.0: {"host": h, "port": p,
                                                      "up": p != 8000, "error": "timed out"}
        with contextlib.redirect_stdout(buf := io.StringIO()):
            ctl.do_explain(args)
        rows = json.loads(buf.getvalue())
        err = [r for r in rows if r["level"] == ctl.ERR and "远端不通" in r["claim"]]
        assert len(err) == 1 and "1.2.3.4:8000" in err[0]["next"], rows
    finally:
        for k, v in old.items():
            setattr(ctl, k, v)


if __name__ == "__main__":
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    try:
        for fn in fns:
            fn()
            print(f"✅ {fn.__name__}")
        print(f"\n{len(fns)} 项通过（ctl 观察层）")
    finally:
        for p in _TMP:
            shutil.rmtree(p, ignore_errors=True)
