#!/usr/bin/env python3
"""契约回归：/upload/image 响应键集（LibTV-DESIGN.md §3.8，§9 缺口 3）。

主进程对上传响应用**恰好键集**校验：顶层只有 name/subfolder/type（可带 asset），
asset 若有则恰好 6 键。原生 ComfyUI 0.49 多返回 asset.preview_url →
不裁就「提交即失败、不产生 running 任务」，是这条链路里最难定位的失败形态。

跑法：python3 test_upload_contract.py
"""
from __future__ import annotations

import json
import os
import sys

# 测试事件绝不能进生产日志（explain 会把它们当生产证据）；必须在 import shim 之前设
os.environ.setdefault("H3_LOG_DIR", os.path.join(os.environ.get("TMPDIR", "/tmp"), "h3_test_logs"))
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "runtime"))
import shim

TOP_KEYS = {"name", "subfolder", "type"}
ASSET_KEYS = set(shim.UPLOAD_ASSET_KEYS)
PROBE = "/tmp/h3_probe"

FULL_ASSET = {"id": "9c1a", "name": "h3-6f1f.png", "asset_hash": "a" * 64,
              "size": 6813551, "mime_type": "image/png", "tags": []}

NATIVE_049 = {"name": "h3-6f1f.png", "subfolder": "", "type": "input",
              "asset": dict(FULL_ASSET, preview_url="/view?filename=h3-6f1f.png&subfolder=&type=input")}

NATIVE_WITH_EXTRA = dict(NATIVE_049, uiuri="ui://x", node_id="114")

INCOMPLETE_ASSET = {"name": "h3-1.png", "subfolder": "", "type": "input",
                    "asset": {k: v for k, v in FULL_ASSET.items() if k != "asset_hash"}}

COMPLIANT = {"name": "h3-1.png", "subfolder": "", "type": "input", "asset": dict(FULL_ASSET)}


def norm(raw: dict) -> dict:
    return json.loads(shim._normalize_upload(json.dumps(raw).encode()))


def test_strips_preview_url_keeps_valid_asset():
    out = norm(NATIVE_049)
    assert set(out) == TOP_KEYS | {"asset"}
    assert set(out["asset"]) == ASSET_KEYS, sorted(out["asset"])


def test_drops_unknown_top_level_keys():
    out = norm(NATIVE_WITH_EXTRA)
    assert set(out) == TOP_KEYS | {"asset"}


def test_incomplete_asset_is_dropped_entirely():
    out = norm(INCOMPLETE_ASSET)
    assert "asset" not in out, "残缺 asset 比不给更糟——asset 是可选字段"
    assert set(out) == TOP_KEYS
    assert out["type"] == "input" and out["name"] == "h3-1.png"


def test_compliant_response_is_byte_identical():
    raw = json.dumps(COMPLIANT).encode()
    assert shim._normalize_upload(raw) == raw


def test_minimal_three_key_response_ok():
    raw = json.dumps({"name": "n.png", "subfolder": "", "type": "input"}).encode()
    assert shim._normalize_upload(raw) == raw


def test_non_json_and_non_dict_pass_through():
    assert shim._normalize_upload(b"not json") == b"not json"
    assert shim._normalize_upload(b'["x"]') == b'["x"]'


def test_idempotent():
    once = shim._normalize_upload(json.dumps(NATIVE_WITH_EXTRA).encode())
    assert shim._normalize_upload(once) == once


def test_real_probe_fixture():
    """有真落盘就用真数据：upload_raw.json = 上游原始，upload.json = 归一化后。"""
    raw_p, out_p = os.path.join(PROBE, "upload_raw.json"), os.path.join(PROBE, "upload.json")
    if not os.path.isfile(raw_p):
        return
    raw = open(raw_p, "rb").read()
    got = shim._normalize_upload(raw)
    obj = json.loads(got)
    assert set(obj) <= TOP_KEYS | {"asset"}, sorted(obj)
    if "asset" in obj:
        assert set(obj["asset"]) == ASSET_KEYS, sorted(obj["asset"])
    if os.path.isfile(out_p):
        assert json.loads(open(out_p, "rb").read()) == obj, "落盘样本与当前实现不一致 → shim 已改，契约需复核"


def test_upload_then_prompt_invariants():
    """上传响应里的 name 必须能原样回到 graph 的 LoadImage 里（文件名不可改写）。"""
    out = norm(NATIVE_049)
    assert out["name"] == NATIVE_049["name"]
    assert out["subfolder"] == "" and out["type"] == "input"


if __name__ == "__main__":
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for fn in fns:
        fn()
        print(f"✅ {fn.__name__}")
    print(f"\n{len(fns)} 项通过（upload 契约）")
