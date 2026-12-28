#!/usr/bin/env python3
"""契约回归：/history 响应的产物项键集（LibTV-DESIGN.md §3.6，§9 缺口 1）。

守的是最脆的一条契约：主进程用**恰好三键**（filename/subfolder/type）校验产物项，
原生 ComfyUI 会多带 id/metadata → 归一化必须裁掉；远端一升级就可能再塞别的键。

跑法：python3 test_history_contract.py
"""
from __future__ import annotations

import json
import os
import sys

# 测试事件绝不能进生产日志（explain 会把它们当生产证据）；必须在 import shim 之前设
os.environ.setdefault("H3_LOG_DIR", os.path.join(os.environ.get("TMPDIR", "/tmp"), "h3_test_logs"))
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "runtime"))
import shim

STRICT_ITEM_KEYS = {"filename", "subfolder", "type"}
PROBE = "/tmp/h3_probe"

# 原生 ComfyUI 0.49 形态：产物项多带 id / metadata
NATIVE = {
    "a1b2c3d4-0001-4f00-8000-000000000001": {
        "prompt": ["x", [], [], None, {}],
        "outputs": {"92": {"images": [{
            "filename": "h3_t2v_00001_.mp4", "subfolder": "ns-1", "type": "output",
            "id": "8f0e", "metadata": {"video": True}}]}},
        "status": {"status_str": "success", "completed": True, "messages": [[]]},
        "meta": {"92": {"node_id": 92}},
    }
}

# fork 形态：本来就恰好三键
FORK = {
    "p2": {"outputs": {"92": {"images": [{"filename": "a.mp4", "subfolder": "ns-2", "type": "output"}]}},
           "status": {"completed": True}}
}

# LoadVideo 类节点也会产 items（r2v / i2v 场景），同样必须被裁键，
# 否则键集校验会在这些节点上炸掉（shim 对全部 outputs 节点裁键，不只 92）
LOADVIDEO = {
    "p3": {"outputs": {
        "92": {"images": [{"filename": "v.mp4", "subfolder": "ns-3", "type": "output"}]},
        "114": {"images": [{"filename": "frame.png", "subfolder": "", "type": "temp",
                            "id": "77", "metadata": {"t": 1}}]}},
        "status": {"completed": True}}
}


def norm(raw: dict) -> dict:
    return json.loads(shim._normalize_history(json.dumps(raw).encode()))


def item_keysets(hist: dict):
    for entry in hist.values():
        for node_out in (entry.get("outputs") or {}).values():
            for kind in ("images", "videos", "gifs", "audio"):
                for item in node_out.get(kind) or []:
                    yield set(item)


def test_trims_extra_keys_to_exactly_three():
    out = norm(NATIVE)
    assert all(ks == STRICT_ITEM_KEYS for ks in item_keysets(out)), list(item_keysets(out))


def test_keeps_all_three_values_intact():
    out = norm(NATIVE)
    item = out[next(iter(out))]["outputs"]["92"]["images"][0]
    src = NATIVE[next(iter(NATIVE))]["outputs"]["92"]["images"][0]
    assert item == {"filename": src["filename"], "subfolder": src["subfolder"], "type": src["type"]}


def test_prompt_and_status_untouched():
    out = norm(NATIVE)
    pid = next(iter(NATIVE))
    assert out[pid]["status"] == NATIVE[pid]["status"]
    assert out[pid]["prompt"] == NATIVE[pid]["prompt"]
    assert set(out) == {pid}


def test_already_strict_response_is_byte_identical():
    raw = json.dumps(FORK).encode()
    assert shim._normalize_history(raw) == raw, "合规响应不该被重写（避免无谓的 reformat）"


def test_loadvideo_nodes_also_trimmed():
    out = norm(LOADVIDEO)
    kss = list(item_keysets(out))
    assert all(ks == STRICT_ITEM_KEYS for ks in kss), kss


def test_non_json_and_non_dict_pass_through():
    assert shim._normalize_history(b"<html>502</html>") == b"<html>502</html>"
    assert shim._normalize_history(b"[1,2]") == b"[1,2]"


def test_idempotent():
    once = shim._normalize_history(json.dumps(NATIVE).encode())
    assert shim._normalize_history(once) == once


def test_real_remote_fixture():
    """有 /tmp/h3_probe 落盘就用真数据再走一遍（每次轮询会覆盖，取当下快照）。"""
    p = os.path.join(PROBE, "remote_history.json")
    if not os.path.isfile(p):
        return
    raw = open(p, "rb").read()
    out = json.loads(shim._normalize_history(raw))
    assert all(ks <= STRICT_ITEM_KEYS for ks in item_keysets(out)), \
        f"真远端 history 归一化后仍有额外键：{[ks for ks in item_keysets(out) if ks > STRICT_ITEM_KEYS]}"


def test_guardian_shape_ok():
    """归一化后的响应必须满足主进程读取路径：恰好 1 个 promptId、含 92、type==output。"""
    out = norm(NATIVE)
    assert len(out) == 1
    entry = next(iter(out.values()))
    assert "92" in entry["outputs"]
    assert entry["outputs"]["92"]["images"][0]["type"] == "output"
    graph = None
    gp = os.path.join(PROBE, "prompt.json")
    if os.path.isfile(gp):
        graph = json.load(open(gp))
    if isinstance(graph, dict) and isinstance(graph.get("prompt"), dict):
        graph = graph["prompt"]          # POST /prompt 的包裹形态
    if isinstance(graph, dict):
        allowed = {"92"} | {nid for nid, n in graph.items()
                            if isinstance(n, dict) and n.get("class_type") in ("LoadVideo", "GetVideoComponents")}
        bad = set(entry["outputs"]) - allowed
        assert not bad, f"outputs 出现未授权节点 {bad}（§3.6 键集：{sorted(allowed)}）"


if __name__ == "__main__":
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for fn in fns:
        fn()
        print(f"✅ {fn.__name__}")
    print(f"\n{len(fns)} 项通过（history 契约）")
