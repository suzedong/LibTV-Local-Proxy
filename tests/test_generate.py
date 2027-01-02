#!/usr/bin/env python3
"""§9 生成闭环（ctl generate / smoke）：选择规则、台账跟随、闸门与失败码判定的回归。

不驱动 GUI、不联网：AppleScript 只被当作「一段文本 + 一份 TSV 输出」，
所有判定（选哪个输入框、这次提交对应哪个 attempt、成没成、smoke 是否豁免）都在 Python 里，所以可测。

跑法：python3 tests/test_generate.py
"""
from __future__ import annotations

import os
import sys
import types

os.environ.setdefault("H3_LOG_DIR", os.path.join(os.environ.get("TMPDIR", "/tmp"), "h3_test_logs"))
ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, ROOT)
import ctl  # noqa: E402

# 画布里真实出现过的两对：底部 Agent 输入框（可提交）+ 首页 compose 区（不可提交）。
# 坐标与尺寸取自 System Events 实测（window 1 @180,71 1440x900）。
CANVAS_TA = {"class": "text area", "path": "1.1.1.2.1.3.1.1", "x": 1039, "y": 845,
             "w": 561, "h": 64, "enabled": True,
             "description": "输入 @ 引用节点，或指定模型完成任务", "value": "本地 H3 视频"}
CANVAS_SEND = {"class": "button", "path": "1.1.1.2.1.3.7", "x": 1574, "y": 921, "w": 24, "h": 24,
               "enabled": True, "description": "发送", "value": ""}
HOME_TA = {"class": "text field", "path": "1.1.1.1.1.1.1.1.1.5.1.1", "x": 314, "y": 703,
           "w": 628, "h": 66, "enabled": True,
           "description": "说出你的创意，或者从下方按钮开始创作", "value": ""}
HOME_SEND = {"class": "button", "path": "1.1.1.1.1.1.1.1.1.6", "x": 1340, "y": 351, "w": 32,
             "h": 32, "enabled": True, "description": "发送", "value": ""}

DUMP_TSV = "\n".join([
    "text area\t1.1.1.2.1.3.1.1\t1039\t845\t561\t64\t1\t输入 @ 引用节点，或指定模型完成任务\t本地 H3 视频",
    "button\t1.1.1.2.1.3.7\t1574\t921\t24\t24\t1\t发送\t",
    # 同一个令牌、但「发送」不在右下 → 不算一对
    "text area\t9.9.9\t100\t100\t300\t60\t1\t输入 @ 引用节点\t",
    "button\t9.9.10\t200\t600\t24\t24\t1\t发送\t",
    # 首页那个：几何上自成一对，但描述没有令牌 → 必须不选（实测空输入框时它自己也是灰的）
    "text field\t1.1.1.1.1.1.1.1.1.5.1.1\t314\t703\t628\t66\t1\t说出你的创意\t",
    "button\t1.1.1.1.1.1.1.1.1.6\t1340\t351\t32\t32\t0\t发送\t",
    "static text\t7.7\t1\t2\t3\t4\t1\t会被解析但选择层不认\t",
    "button\tbroken\tx\ty\tz\tq\t1\t发送\t",
])


def row(**kw):
    base = {"attemptId": "a", "ordinal": None, "phase": "succeeded", "terminalReason": None,
            "namespace": None, "runtimeGeneration": 1, "progress": 100, "stage": "done",
            "delivered": True, "progressAtMs": 0, "createdAtMs": 0, "path": "/dev/null"}
    base.update(kw)
    return base


def test_ax_rows():
    rows = ctl.ax_rows(DUMP_TSV)
    assert len(rows) == 7, f"应解析 7 行（坐标不是整数的那行丢掉），实得 {len(rows)}"
    ta = rows[0]
    assert (ta["x"], ta["y"], ta["w"], ta["h"]) == (1039, 845, 561, 64)
    assert ta["enabled"] is True and ta["class"] == "text area"
    assert rows[5]["enabled"] is False and rows[5]["path"] == HOME_SEND["path"], "enabled=0 必须读成 False"
    assert all("x" != r["x"] for r in rows), "坐标不是整数的那行应被丢弃"
    # 描述里带空格不能被切开，值里的空格同理
    assert "引用节点" in rows[0]["description"]
    # static text 之类会进表（解析层不挑类别），但选择层不会把它当输入框
    assert any(r["class"] == "static text" for r in rows)
    assert all(r["class"] != "static text" for r in ctl.pick_composers(rows))


def test_pick_composers_token_is_hard():
    hits = ctl.pick_composers(ctl.ax_rows(DUMP_TSV))
    assert len(hits) == 1, f"只应命中底部 Agent 输入框，实得 {[h['path'] for h in hits]}"
    assert hits[0]["path"] == CANVAS_TA["path"]
    assert hits[0]["send"] == CANVAS_SEND["path"], "提交对里要带出「发送」，便于核对"


def test_pick_composers_needs_a_send_pair():
    rows = [dict(CANVAS_TA), dict(CANVAS_SEND, enabled=False)]
    assert len(ctl.pick_composers(rows)) == 1, \
        "空输入框时「发送」必然是灰的 —— 启用发生在贴上台词之后，枚举阶段不能拿它当闸"
    assert ctl.pick_composers(rows)[0]["send_enabled"] is False
    # 按钮离得太远（在输入框左上方）→ 不算同一对
    rows = [dict(CANVAS_TA), dict(CANVAS_SEND, x=200, y=600)]
    assert ctl.pick_composers(rows) == []
    # 紧贴右下角的 slack 内仍算同一对
    rows = [dict(CANVAS_TA), dict(CANVAS_SEND, x=CANVAS_TA["x"] + CANVAS_TA["w"] + 10,
                                 y=CANVAS_TA["y"] + CANVAS_TA["h"] + 10)]
    assert len(ctl.pick_composers(rows)) == 1


def test_pick_composers_ambiguity_is_visible():
    rows = [dict(CANVAS_TA), dict(CANVAS_SEND),
            dict(CANVAS_TA, path="8.8.8", x=CANVAS_TA["x"], y=CANVAS_TA["y"] - 300),
            dict(CANVAS_SEND, path="8.8.9", y=CANVAS_SEND["y"] - 300)]
    assert len(ctl.pick_composers(rows)) == 2, "两个候选要能被调用方看到并拒绝，而不是挑一个"


def test_new_attempts_by_ordinal():
    rows = [row(ordinal=17), row(ordinal=16), row(ordinal=None), row(ordinal="18")]
    assert [ctl.ordinal_of(r) for r in rows] == [17, 16, -1, 18]
    got = ctl.new_attempts(rows, 17)
    assert [ctl.ordinal_of(r) for r in got] == [18], "只认严格大于基线的 ordinal，缺 ordinal 的丢"
    assert ctl.new_attempts([row(ordinal=17), row(ordinal=16)], 17) == []
    assert ctl.new_attempts([row(ordinal="x")], 17) == []


def test_gen_outcome_matrix():
    code, verdict, hint = ctl.gen_outcome(None, False)
    assert code == 1 and "没有新 attempt" in verdict and "tail" in hint
    code, verdict, _ = ctl.gen_outcome(row(ordinal=18, phase="running", delivered=False), True)
    assert code == 1 and "仍是 running" in verdict, f"到点仍未落终态必须非 0：{verdict}"
    code, verdict, _ = ctl.gen_outcome(row(ordinal=18, phase="succeeded", delivered=True), True)
    assert code == 0, "已经 succeeded+delivered 就不算超时失败"
    code, verdict, _ = ctl.gen_outcome(row(ordinal=18, phase="succeeded", delivered=False), False)
    assert code == 1 and "delivered=False" in verdict, "succeeded 但没回流 = 没成"
    code, verdict, hint = ctl.gen_outcome(row(ordinal=18, phase="failed", terminalReason="runtime-crashed",
                                                delivered=False), False)
    assert code == 1 and "explain" in hint and "runtime-crashed" in verdict


def _args(**kw):
    d = dict(prompt=ctl.DEFAULT_PROMPT, require=ctl.GENERATE_TOKEN, appear=2, wait=2,
             no_wait=False, dry_run=False, allow_parallel=False, json=False,
             find_timeout=0, tab="")
    d.update(kw)
    return types.SimpleNamespace(**d)


def test_processing_button_is_not_a_submit_pair():
    """§11.2 实测：attempt 在飞时画布 composer 的「发送」会变成「处理中」（#20 在跑时 AX 读到的）。

    所以「两个画布节点同时生成」在 v1.1.21 的画布路径上没有入口 —— 这也是
    `ctl generate --allow-parallel` 那次在**发现阶段**就被拒的原因（不是我方闸失效）。
    """
    rows = [dict(CANVAS_TA), dict(CANVAS_SEND, description="处理中", enabled=True)]
    assert ctl.pick_composers(rows) == [], "「处理中」不是提交对，绝不能按 Return"
    # 同一个位置换回「发送」就又能提交（按钮文案是唯一的判据，坐标会变）
    assert len(ctl.pick_composers([dict(CANVAS_TA), dict(CANVAS_SEND)])) == 1


def test_gates_refuse_before_touching_gui():
    # 提示词里没有「本地 H3 视频」→ 可能落到云端链路（花积分且不验证这两条通路）
    for p in ("生成一只猫", ctl.GENERATE_TOKEN.replace("视频", "")):
        try:
            ctl.do_generate(_args(prompt=p))
            raise AssertionError(f"缺令牌的提示词应被拒绝：{p!r}")
        except ctl.Refused as exc:
            assert "云端" in str(exc), f"拒绝理由要说清代价：{exc}"
    for p in ("", "   "):
        try:
            ctl.do_generate(_args(prompt=p))
            raise AssertionError("空提示词应被拒绝")
        except ctl.Refused as exc:
            assert "为空" in str(exc)
    # 已有 attempt 在跑 → 别点第二次（§11.2：实测产品层根本没有并发入口）
    old = ctl.running_tasks
    old_bundles = ctl.bundles
    ctl.running_tasks = lambda *a, **k: [row(ordinal=18, phase="running", delivered=False)]
    ctl.bundles = lambda: []          # 万一放行，也别去碰真 UI
    try:
        for kw in (dict(), dict(require="")):
            try:
                ctl.do_generate(_args(**kw))
                raise AssertionError("running 时应拒绝 generate")
            except ctl.Refused as exc:
                assert "未落终态" in str(exc), f"要指名是谁在跑：{exc}"
        # --allow-parallel 只松这一道闸（§11.2 的验收入口），后面的闸一个都不能少
        try:
            ctl.do_generate(_args(allow_parallel=True))
            raise AssertionError("没有副本时本该拒绝（拒在别处才说明它越过了 running 闸）")
        except ctl.Refused as exc:
            assert "未落终态" not in str(exc), f"--allow-parallel 不该再被 running 闸挡：{exc}"
            assert "ctl.py launch" in str(exc), f"应停在副本闸：{exc}"
    finally:
        ctl.running_tasks = old
        ctl.bundles = old_bundles


def test_flow_submit_then_track():
    """dump → 选择 → submit → 台账出现新 attempt → 终态：整条只依赖被替换的取数函数。"""
    old = {k: getattr(ctl, k) for k in
           ("running_tasks", "bundles", "task_rows", "system_stats", "managed_pids",
            "run_osascript")}
    seen = {"os": [], "rows": 0}

    def fake_os(path, argv=None, timeout=180.0):
        seen["os"].append((path, list(argv or [])))
        return (0, DUMP_TSV) if path.endswith("dump.applescript") else (0, "OK focused=yes pasted=yes cleared=yes val_after=")

    def fake_rows(limit=6):
        seen["rows"] += 1
        # 第一次读 = 基线（只有 #17）；之后 = 新的 #18 已交付
        if seen["rows"] <= 1:
            return [row(ordinal=17, createdAtMs=1)]
        return [row(ordinal=18, phase="succeeded", delivered=True, createdAtMs=2,
                    namespace="5a952b5c-92b4-4512-b818-12d6ff629672")]

    ctl.running_tasks = lambda *a, **k: []
    ctl.bundles = lambda: [{"path": "/private/tmp/LibTV-T.app",
                            "asar": "/private/tmp/LibTV-T.app/Contents/Resources/app.asar",
                            "sha": "x", "mtime": 1, "pids": [7944]}]
    ctl.task_rows = fake_rows
    ctl.system_stats = lambda host, port, timeout=4.0: {"host": host, "port": port, "up": True,
                                                        "version": "0.49.3", "os": "linux",
                                                        "gpus": [{"name": "RTX 4090",
                                                                  "vram_free_gb": 20.0,
                                                                  "vram_total_gb": 24.0}]}
    ctl.managed_pids = lambda: [40908]
    ctl.run_osascript = fake_os
    try:
        assert ctl.do_generate(_args()) == 0, "succeeded+delivered 的这次生成应 exit 0"
        assert len(seen["os"]) == 2, f"cleared=yes 不该触发任何兜底，实得 {seen['os']}"
        submit_path, submit_argv = seen["os"][1]
        assert submit_path.endswith("submit.applescript")
        assert submit_argv[0] == CANVAS_TA["path"], "提交必须落在选中的那个输入框上"
        assert submit_argv[1] == "text area" and submit_argv[2:6] == ["1039", "845", "561", "64"], \
            "class 与坐标要一起交给 submit 做二次闸"
        assert submit_argv[6] == ctl.AX_PROMPT and os.path.isfile(ctl.AX_PROMPT)
        assert submit_argv[7] == CANVAS_SEND["path"], "「发送」的路径也要交给 submit，贴完再看它亮没亮"
        assert ctl.GENERATE_TOKEN in open(ctl.AX_PROMPT, encoding="utf-8").read()
    finally:
        for k, v in old.items():
            setattr(ctl, k, v)


def _fallback_env(submit_out, land_after_click, calls):
    """构造 1.1.23 场景：submit 报 cleared=no，兜底点击后台账才出现 #18。"""
    old = {k: getattr(ctl, k) for k in
           ("running_tasks", "bundles", "task_rows", "system_stats", "managed_pids",
            "run_osascript", "subprocess")}
    st = {"clicks": 0, "keys": 0}

    def fake_os(path, argv=None, timeout=180.0, js=False):
        calls.append((path, list(argv or []), js))
        if path.endswith("dump.applescript"):
            return 0, DUMP_TSV
        if path.endswith("submit.applescript"):
            return 0, submit_out
        if path.endswith("key_return.js"):
            st["keys"] += 1
            return 0, "key 36"
        st["clicks"] += 1
        return 0, "clicked " + ",".join(argv or [])

    def fake_rows(limit=6):
        landed = (st["keys"] >= 1 and land_after_click == "key") or \
                 (st["clicks"] >= 1 and land_after_click == "click")
        if landed:
            return [row(ordinal=18, phase="succeeded", delivered=True, createdAtMs=2),
                    row(ordinal=17, createdAtMs=1)]
        return [row(ordinal=17, createdAtMs=1)]

    class FakeSP:
        @staticmethod
        def run(cmd, **kw):
            calls.append(("screencapture", list(cmd), False))
            return types.SimpleNamespace(returncode=0, stdout="", stderr="")

    ctl.running_tasks = lambda *a, **k: []
    ctl.bundles = lambda: [{"path": "/private/tmp/LibTV-T.app", "asar": "x", "sha": "x",
                            "mtime": 1, "pids": [7944]}]
    ctl.task_rows = fake_rows
    ctl.system_stats = lambda host, port, timeout=4.0: {"host": host, "port": port, "up": False,
                                                        "error": "down", "gpus": []}
    ctl.managed_pids = lambda: []
    ctl.run_osascript = fake_os
    ctl.subprocess = FakeSP
    return old, st


def _restore(old):
    for k, v in old.items():
        setattr(ctl, k, v)


SEND_GEOM = "1574,921,24,24"
SUBMIT_NO_CLEAR = ("OK focused=yes pasted=yes send=enabled cleared=no sendGeom="
                   + SEND_GEOM + " val_after=一只橘猫")


def test_fallback_real_key_return_lands():
    """v1.1.23：AX Return 失灵（cleared=no）→ CGEvent 真键盘 Return 落地，不必点鼠标。"""
    calls = []
    old, _ = _fallback_env(SUBMIT_NO_CLEAR, "key", calls)
    try:
        assert ctl.do_generate(_args()) == 0
    finally:
        _restore(old)
    paths = [p for p, _, _ in calls]
    assert any(p.endswith("key_return.js") for p in paths), f"应走真键盘兜底：{paths}"
    kr = next(a for p, a, j in calls if p.endswith("key_return.js"))
    assert kr[0] == "36" and kr[1:] == ["1586", "933"], f"Return 键码 + 鼠标移回发送中心：{kr}"
    assert not any(p.endswith("click.js") for p in paths), "真键盘已落地就不该再点鼠标"


def test_fallback_pointer_click_last_and_once():
    """真键盘也无效 → 真指针点「发送」中心，且台账一确认就停，绝不连点。"""
    calls = []
    old, st = _fallback_env(SUBMIT_NO_CLEAR, "click", calls)
    try:
        assert ctl.do_generate(_args()) == 0
    finally:
        _restore(old)
    assert st["keys"] == 1 and st["clicks"] == 1, f"各一次：{st}"
    click = next((p, a, j) for p, a, j in calls if p.endswith("click.js"))
    assert click[1] == ["1586", "933"] and click[2] is True, \
        f"点的是按钮中心（1574+24//2, 921+24//2），走 JXA：{click}"


def test_fallback_refuses_when_nothing_lands():
    """三种方式都没让台账前进 → 拒绝并说清，不是继续轮询假装提交了。"""
    calls = []
    old, _ = _fallback_env(SUBMIT_NO_CLEAR, None, calls)
    try:
        ctl.do_generate(_args())
        raise AssertionError("台账不动时应拒绝")
    except ctl.Refused as exc:
        assert "都没让台账出现" in str(exc), f"要说清试过什么：{exc}"
    finally:
        _restore(old)
    paths = [p for p, _, _ in calls]
    assert sum(p.endswith("click.js") for p in paths) == 1, "点击兜底只许一次"


def test_fallback_without_geom_refuses_before_touching_mouse():
    """sendGeom 缺失（unverified 分支）→ 不盲点，直接拒绝让人工收尾。"""
    out = "OK focused=yes pasted=yes send=unverified cleared=no sendGeom= val_after=x"
    assert ctl.send_geom_center(out) is None
    calls = []
    old, _ = _fallback_env(out, None, calls)
    try:
        ctl.do_generate(_args())
        raise AssertionError("拿不到几何时应拒绝")
    except ctl.Refused as exc:
        assert "无法兜底" in str(exc)
    finally:
        _restore(old)
    assert not any(p.endswith("click.js") or p.endswith("key_return.js")
                   for p, _, _ in calls), "没有几何依据就一个事件都不发"


def test_send_geom_center_parsing():
    assert ctl.send_geom_center("... sendGeom=1574,921,24,24 ...") == (1586, 933)
    assert ctl.send_geom_center("sendGeom=100,100,0,24") is None
    assert ctl.send_geom_center("sendGeom= val_after=x") is None
    assert ctl.send_geom_center("") is None



def test_submit_error_never_polls():
    """submit 的 ERR 分支都在按 Return 之前退出 → 不能出现「以为提交了」的轮询。"""
    old = {k: getattr(ctl, k) for k in
           ("running_tasks", "bundles", "task_rows", "system_stats", "managed_pids",
            "run_osascript")}
    rows_calls = [0]

    def fake_os(path, argv=None, timeout=180.0):
        return (0, DUMP_TSV) if path.endswith("dump.applescript") else (0, "ERR not_focused")

    def fake_rows(limit=6):
        rows_calls[0] += 1
        return [row(ordinal=17)]

    ctl.running_tasks = lambda *a, **k: []
    ctl.bundles = lambda: [{"path": "/private/tmp/LibTV-T.app", "asar": "x", "sha": "x",
                            "mtime": 1, "pids": [7944]}]
    ctl.task_rows = fake_rows
    ctl.system_stats = lambda host, port, timeout=4.0: {"host": host, "port": port, "up": False,
                                                        "error": "down", "gpus": []}
    ctl.managed_pids = lambda: []
    ctl.run_osascript = fake_os
    try:
        ctl.do_generate(_args())
        raise AssertionError("submit 报 ERR 应拒绝而不是继续")
    except ctl.Refused as exc:
        assert "没有第二次提交" in str(exc)
    finally:
        for k, v in old.items():
            setattr(ctl, k, v)
    assert rows_calls[0] == 1, "提交失败后不该开始轮询台账"


def test_proxy_pids_only_matches_this_projects_python_script():
    commands = [
        f"101 /usr/bin/python3 {ctl.PROXY_SRC} --multi",
        "102 /usr/bin/python3 /tmp/other-project/runtime/proxy.py --multi",
        f"103 /opt/homebrew/bin/python3 {os.path.join(ctl.SERVICE_DIR, 'proxy.py')} --multi",
        f"104 vim {ctl.PROXY_SRC}",
        f"105 /usr/bin/python3 {ctl.PROXY_SRC}.bak",
        "106 /usr/bin/python3 -m proxy --multi",
    ]
    old_run = ctl.subprocess.run

    def fake_run(argv, **kwargs):
        assert argv[:2] == ["ps", "-axo"]
        return types.SimpleNamespace(returncode=0, stdout="\n".join(commands), stderr="")

    ctl.subprocess.run = fake_run
    try:
        assert ctl.proxy_pids() == [101, 103]
        assert ctl.proxy_pids(include_service=False) == [101]
    finally:
        ctl.subprocess.run = old_run


def test_design_view_only_warns_for_unmanaged_live_backend():
    checks = [{"name": "远端 8000", "level": ctl.OK},
              {"name": "LibTV 自身", "level": ctl.ERR}]

    def health(responding, managed):
        state = {"checks": checks, "status": {"design": {
            "responding": responding, "managed": managed}}}
        return ctl.view_health(state, True)

    assert health(False, False) == (0, 0, 1, 0), "Design 正常停止不该计 WARN"
    assert health(True, True) == (0, 0, 1, 0)
    assert health(True, False) == (0, 1, 1, 0), "非我方占用 18188 应提示归属"


def test_run_osascript_keeps_final_empty_tsv_column():
    old = ctl.subprocess.run
    line = "button\te334\t1574\t921\t24\t24\t0\t发送\t"

    def fake_run(cmd, **_kwargs):
        return ctl.subprocess.CompletedProcess(cmd, 0, stdout=line + "\n", stderr="")

    ctl.subprocess.run = fake_run
    try:
        rc, out = ctl.run_osascript("/tmp/unused.applescript")
    finally:
        ctl.subprocess.run = old
    assert rc == 0 and out == line
    rows = ctl.ax_rows(out)
    assert len(rows) == 1 and rows[0]["path"] == "e334" and rows[0]["value"] == ""


def test_discover_composers_uses_entire_contents_fallback():
    old = ctl.run_osascript
    calls = []
    entire_tsv = "\n".join([
        "text area\te101\t1039\t845\t561\t64\t1\t输入 @ 引用节点，或指定模型完成任务\t ",
        "button\te202\t1574\t921\t24\t24\t0\t发送\t",
    ])

    def fake_os(path, argv=None, timeout=180.0, js=False):
        calls.append(path)
        if path == ctl.AX_DUMP:
            return 0, ""
        if path == ctl.AX_DUMP_ALL:
            return 0, entire_tsv
        raise AssertionError(f"不该执行脚本：{path}")

    ctl.run_osascript = fake_os
    try:
        hits = ctl.discover_composers(baseline=99)
    finally:
        ctl.run_osascript = old
    assert calls == [ctl.AX_DUMP, ctl.AX_DUMP_ALL]
    assert len(hits) == 1 and hits[0]["path"] == "e101"
    assert hits[0]["send"] == "e202" and hits[0]["send_enabled"] is False


ENTIRE_TSV = "\n".join([
    "text area\te101\t1039\t845\t561\t64\t1\t输入 @ 引用节点，或指定模型完成任务\t ",
    "button\te202\t1574\t921\t24\t24\t0\t发送\t",
])


def test_hard_ax_error_does_not_retry():
    """快速遍历本身失败（没授权 / System Events 起不来）→ 重试也不会变，立刻拒绝。"""
    old = ctl.run_osascript
    calls = []

    def fake_os(path, argv=None, timeout=180.0, js=False):
        calls.append(path)
        return 1, "Not authorized for assistive access"

    ctl.run_osascript = fake_os
    try:
        ctl.discover_composers(timeout=30, baseline=99, interval=0.05)
        raise AssertionError("枚举失败应拒绝")
    except ctl.Refused as exc:
        assert "辅助功能" in str(exc)
    finally:
        ctl.run_osascript = old
    assert calls == [ctl.AX_DUMP], f"硬错误不该重试，也不该走回退：{calls}"


def test_empty_enumeration_retries_then_finds():
    """画布 DOM 只在项目页被激活后才挂上：一轮空不等于没有，要在窗口内再枚举。"""
    old = ctl.run_osascript
    calls = []

    def fake_os(path, argv=None, timeout=180.0, js=False):
        calls.append(path)
        if path == ctl.AX_DUMP:
            return (0, "") if calls.count(ctl.AX_DUMP) < 2 else (0, ENTIRE_TSV)
        if path == ctl.AX_DUMP_ALL:
            return 0, ""
        raise AssertionError(f"不该执行脚本：{path}")

    ctl.run_osascript = fake_os
    try:
        hits = ctl.discover_composers(timeout=10, baseline=99, interval=0.05)
    finally:
        ctl.run_osascript = old
    assert len(hits) == 1 and hits[0]["path"] == "e101"
    assert calls.count(ctl.AX_DUMP) == 2, f"第二轮才命中：{calls}"


def test_late_rounds_skip_the_slow_entire_contents_fallback():
    """窗口只剩几秒时别再启动 `entire contents`（19–36 s，深树实测能到 100 s+）。"""
    old = {k: getattr(ctl, k) for k in ("run_osascript", "task_rows")}
    calls = []
    ctl.run_osascript = lambda path, argv=None, timeout=180.0, js=False: (calls.append(path) or (0, ""))
    ctl.task_rows = lambda limit=6: []
    try:
        ctl.discover_composers(timeout=1.0, baseline=0, interval=0.3)
        raise AssertionError("窗口到点应拒绝")
    except ctl.Refused:
        pass
    finally:
        for k, v in old.items():
            setattr(ctl, k, v)
    assert calls.count(ctl.AX_DUMP_ALL) == 1, f"只有首轮该走整窗回退：{calls}"
    assert calls.count(ctl.AX_DUMP) >= 3, f"窗口内应多枚举几轮：{calls}"


def test_retry_gate_aborts_when_ledger_already_moved():
    """#29→#30 的教训：枚举不到但台账已有新 attempt = 上次提交只是落地慢。

    这时再点一次「发送」= 同参数白跑一张卡，所以必须**拒绝并停止**，而不是继续重试。
    """
    old = {k: getattr(ctl, k) for k in ("run_osascript", "task_rows")}
    calls = []
    ctl.run_osascript = lambda path, argv=None, timeout=180.0, js=False: (
        calls.append(path) or (0, ""))
    ctl.task_rows = lambda limit=6: [row(ordinal=30, phase="running", delivered=False)]
    try:
        ctl.discover_composers(timeout=600, baseline=29, interval=0.05)
        raise AssertionError("台账已前进时不该继续重试")
    except ctl.Refused as exc:
        assert "别再重试" in str(exc) and "#30" in str(exc), f"要说清是谁已经落地：{exc}"
        assert "smoke --attempt 30" in str(exc), "要给下一步，而不是让人再点一次"
    finally:
        for k, v in old.items():
            setattr(ctl, k, v)
    assert calls == [ctl.AX_DUMP, ctl.AX_DUMP_ALL], f"只该枚举一轮：{calls}"


def test_timeout_message_says_what_to_do():
    old = {k: getattr(ctl, k) for k in ("run_osascript", "task_rows")}
    ctl.run_osascript = lambda path, argv=None, timeout=180.0, js=False: (0, "")
    ctl.task_rows = lambda limit=6: [row(ordinal=29)]
    try:
        ctl.discover_composers(timeout=0.2, baseline=29, interval=0.05)
        raise AssertionError("窗口到点应拒绝")
    except ctl.Refused as exc:
        assert "输入 @ 引用节点" in str(exc) and "--tab" in str(exc) and "ordinal" in str(exc)
    finally:
        for k, v in old.items():
            setattr(ctl, k, v)


def test_pick_tab_hit_skips_close_and_new():
    """标签条实测（token=项目）：容器 group + 当前标签 button + 「关闭试验项目」+「新建项目」。

    后两个必须排掉 —— 点错就是关掉项目或弹菜单，而不是切视图。
    """
    rows = [["group", "256", "112", "240", "32", "项目标签页"],
            ["button", "262", "112", "208", "32", "试验项目"],
            ["button", "470", "118", "20", "20", "关闭试验项目"],
            ["pop up button", "500", "112", "32", "32", "新建项目"]]
    hit, dropped = ctl.pick_tab_hit(rows, "项目")
    assert hit == rows[1], f"应点当前标签按钮，实得 {hit}"
    assert dropped == [rows[2], rows[3]], "关闭 / 新建类控件要排掉并说明"
    # 完全同名优先于「任意 button」
    assert ctl.pick_tab_hit(rows, "试验项目")[0] == rows[1]
    assert ctl.pick_tab_hit([], "项目") == (None, [])
    # 只剩被排掉的控件 → 宁可不点
    assert ctl.pick_tab_hit([rows[2], rows[3]], "项目")[0] is None


def test_tab_click_is_a_real_hid_tap_not_axpress():
    """标签页是 React 组件：AXPress / AXPick / 写 AXSelected 都不切视图，只有 CGEvent 真点有效。"""
    tab_src = ctl.AX_TAB_SRC.replace("@PROC@", ctl.AX_PROC)
    click_src = ctl.AX_CLICK_SRC
    key_src = ctl.AX_KEY_RETURN_SRC
    assert "@PROC@" not in tab_src and ctl.AX_PROC in tab_src
    assert "CGEventPost" in click_src and "kCGHIDEventTap" in click_src
    assert "kCGEventLeftMouseDown" in click_src and "kCGEventLeftMouseUp" in click_src
    assert "NSThread.sleepForTimeInterval" in click_src and "$.USleep" not in click_src, \
        "ObjC.bind() 里没有 USleep，会报 $.$ is not a function"
    assert "AXPress" not in click_src and "AXSelected" not in click_src
    assert "CGEventCreateKeyboardEvent" in key_src and "kCGHIDEventTap" in key_src, \
        "1.1.23 起 AX key code 失灵，兜底 Return 必须走 HID tap 的 down+up 配对"
    assert "$.USleep" not in key_src

    old = ctl.run_osascript
    seen = []

    def fake_os(path, argv=None, timeout=180.0, js=False):
        seen.append((path, list(argv or []), js))
        if path.endswith("tab.applescript"):
            return 0, "button\t100\t100\t120\t28\tP1 试验项目"
        return 0, "click (160, 114)"

    ctl.run_osascript = fake_os
    try:
        ctl.click_tab("试验项目")
    finally:
        ctl.run_osascript = old
    assert seen[0][0] == ctl.AX_TAB and seen[0][1] == ["试验项目"]
    assert seen[1] == (ctl.AX_CLICK, ["160", "114"], True), "点的是元素中心（整数坐标），且走 JXA"
    assert os.path.isfile(ctl.AX_CLICK), "JXA 脚本要落盘才能被 osascript -l JavaScript 执行"


def test_applescript_sources_are_embedded_and_named():
    """两份脚本是内联的（部署形态与 shim 同理：不额外落模块），且占位符必须被替换掉。"""
    dump = ctl.ax_src(ctl.AX_DUMP_SRC)
    dump_all = ctl.ax_src(ctl.AX_DUMP_ALL_SRC)
    sub = ctl.ax_src(ctl.AX_SUBMIT_SRC)
    assert "@PROC@" not in dump and "@PROC@" not in dump_all and "@PROC@" not in sub
    assert ctl.AX_PROC in dump and ctl.AX_PROC in dump_all and ctl.AX_PROC in sub
    assert "properties of every UI element" in dump, "整层取属性是快速枚举的关键"
    assert "entire contents of window 1" in dump_all, "快速 walk 漏节点时要有整窗回退"
    assert "on elemAtPath" in sub and "entire contents of window 1" in sub, "e<N> 路径必须能重新定位"
    assert "key code 36" in sub and "AXPress" not in sub, \
        "主路径仍是 Return（≤1.1.22 有效）；1.1.23 的失灵由 Python 侧 CGEvent 兜底"
    assert "sendGeom=" in sub, "OK 行要报「发送」按钮几何，供真指针/真键盘兜底定位中心"
    assert "does not contain needle" in sub, "粘贴没落上就绝不按 Return"
    assert "send_disabled_after_paste" in sub, "贴完后台词还在而「发送」仍灰 → 这次点不出去，要在 Return 之前退出"


def main_failure_event(msg, attempt_id="a", failures=None):
    data = {}
    if attempt_id is not None:
        data["attemptId"] = attempt_id
    if failures is not None:
        data["failures"] = failures
    return {"msg": msg, "data": data}


def test_smoke_waives_one_matching_delivered_observation_timeout():
    ev = main_failure_event("h3-observation-failed", failures=1)
    bad, waived = ctl.classify_main_failures([ev], "a", True)
    assert bad == {} and waived == 1


def test_smoke_observation_waiver_requires_all_conditions():
    ev = main_failure_event("h3-observation-failed", failures=1)
    cases = [
        ("failures>1", [main_failure_event("h3-observation-failed", failures=2)], "a", True),
        ("重复失败", [ev, ev], "a", True),
        ("attempt 不匹配", [ev], "b", True),
        ("缺 attemptId", [main_failure_event("h3-observation-failed", None, 1)], "a", True),
        ("未成功交付", [ev], "a", False),
        ("已 abandoned", [ev, main_failure_event("h3-observation-abandoned")], "a", True),
    ]
    for label, events, attempt_id, delivered in cases:
        bad, waived = ctl.classify_main_failures(events, attempt_id, delivered)
        assert waived == 0, label
        assert bad.get("h3-observation-failed") or bad.get("h3-observation-abandoned"), label


def test_smoke_does_not_waive_other_main_failures():
    events = [main_failure_event("h3-observation-failed", failures=1),
              main_failure_event("generation-failed")]
    bad, waived = ctl.classify_main_failures(events, "a", True)
    assert waived == 1, "单次超时本身可降级，但不能把其他失败码一起吞掉"
    assert bad == {"generation-failed": 1}


def test_smoke_abandoned_without_observation_is_still_error():
    bad, waived = ctl.classify_main_failures(
        [main_failure_event("h3-observation-abandoned")], "a", True)
    assert waived == 0 and bad == {"h3-observation-abandoned": 1}


if __name__ == "__main__":
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for fn in fns:
        fn()
        print(f"✅ {fn.__name__}")
    print(f"\n{len(fns)} 项通过（generate/smoke 生成闭环）")
