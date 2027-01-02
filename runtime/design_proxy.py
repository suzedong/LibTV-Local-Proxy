#!/usr/bin/env python3
"""MiniMax Design L1：把 LAN ComfyUI 伪装成插件托管的 18188 后端。

只做三件事：
  1. HTTP/WebSocket 透传；仅改写 GET /system_stats（含 /api 前缀）的 system.argv；
  2. 预置 backend/current.json、.ready 与 backend-state.json，避免下载后端；
  3. 按 client_id / prompt_id / 上传文件名维持上游实例亲和。

不转换 workflow、不归一化 history、不接管 Design 云 API。
"""
from __future__ import annotations

import argparse
import base64
import collections
import hashlib
import http.client
import json
import os
import platform
import queue
import re
import signal
import socket
import struct
import sys
import tempfile
import threading
import time
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import shim  # noqa: E402

MARKER = "libtv-local-proxy"
BACKUP_SUFFIX = ".libtv-proxy-backup"
DEFAULT_DATA_DIR = (os.environ.get("HUB_PLUGIN_DATA_DIR")
                    or os.path.expanduser("~/.hub/plugin-data/comfyui"))
DEFAULT_PLUGIN_DIR = "/Applications/MiniMax Design.app/Contents/Resources/bundled-plugins/comfyui"
# 上游集群不写死在这里：与两条 H3 通路读同一份配置（shim.upstream_cluster()，单入口 × 三实例端口），
# 换口时三条线一起换。Router 的上游名单变了会让 router-routes.json 的亲和自动失效（_load 比对 upstreams）。
QUEUE_FETCH_TIMEOUT = 10
QUEUE_CACHE_TTL = 0.5
# gateway 提交本地任务的硬预算约 60 s；素材暂存的 HEAD + 全部上传**共享**这一段预算（不是每步各 45 s，
# 那样两段能叠到 90 s，又把 gateway 甩在前面了）。实测这条链路传 5.3 MB ≈ 11.6 s（8000 侧
# head_ms 165 / upload_ms 11560），20 s 对最大的素材贴边，所以给 45 s：够慢链路传完，
# 又必然早于 gateway 的 60 s 结论。预算用尽直接 504，绝不退回 300 s 的静默透传。
MEDIA_STAGE_TIMEOUT = 45
# compile 是 gateway 起一个 headless ComfyUI 前端、经我们连打几十上百个请求（RESEARCH §2 实测：
# 单次 compile 里 /extensions/*/js/*.js 约 50 个、再加 /scripts/app.js|api.js，以及**上百个**
# /api/global_subgraphs/<sha256>）。这些内容对同一份远端安装是不变的，逐个透传会在远端忙时按
# 0.5–7 s/个串行推进，把 gateway 的 60 s 预算吃光（LOCAL_MODEL_PREPARATION_FAILED）。
# 只缓存两类「地址即内容」的 GET 200：
#   1. /extensions/*、/scripts/*              跟着远端安装走；
#   2. /api/global_subgraphs/<sha256>          URL 里就是内容哈希，变了自然换键，无需失效逻辑。
# 键是 (实例, 完整 path)：不同实例的扩展集可能不同。/api/* 其余端点依 userdata 变、
# /view 是产物，一律不碰。
STATIC_CACHE_PREFIXES = ("/extensions/", "/scripts/")
# 内容寻址：64 位（或至少 16 位）hex 的 sha 路径，只认这种，别把 /api/global_subgraphs 列表也缓存了
STATIC_CACHE_ADDRESSED = re.compile(r"^/(?:api/)?global_subgraphs/[0-9a-f]{16,}$")
STATIC_CACHE_TTL = 6 * 3600.0
STATIC_CACHE_MAX_ITEM = 4 * 1024 * 1024
STATIC_CACHE_MAX_BYTES = 128 * 1024 * 1024
STATIC_CACHE_MAX_ENTRIES = 4096
STATIC_CACHE_EVENT_SECS = 60.0
DEFAULT_PORT = 18188
DEFAULT_GATEWAY = "http://127.0.0.1:8001"
# 同一批实例的两条物理链路入口（业务上不区分）。我们只连一个，远端 argv 里出现的另一个
# 要换掉，否则 Design 内置 agent 会去探一条已经不通的链路。
LINK_HOSTS = ("10.203.3.52", "121.17.49.99")
H3_MODEL_SWAPS = {
    6: ("UNETLoader", "minimax_h3_fl2va_bf16.safetensors",
        "minimax_h3_fl2va_pruned_int8_convrot.safetensors", "unet_name"),
    13: ("CLIPLoader", "qwen3vl_32b_minimax_h3_bf16.safetensors",
         "qwen3vl_32b_minimax_h3_nvfp4_awq.safetensors", "clip_name"),
}
H3_OFFICIAL_DEPENDENCIES = (
    ("diffusion_models", "minimax_h3_fl2va_bf16.safetensors"),
    ("text_encoders", "qwen3vl_32b_minimax_h3_bf16.safetensors"),
    ("vae", "minimax_h3_video_vae_fp16.safetensors"),
    ("vae", "minimax_h3_audio_vae_fp32.safetensors"),
)


def h3_template_id(name: str) -> str:
    digest = base64.urlsafe_b64encode(name.encode("utf-8")).decode("ascii").rstrip("=")
    return "template:" + digest


# template name, local filename, canonical graph sha, registered source sha, root widgets
H3_VARIANT_ROWS = (
    ("minimax_h3_int8_t2v_official_ir_2k", "design-h3-light-ir2k-t2v-remote.json",
     "6bf532d58f910a7561f4f414d09f25d6567ef25a7e58761654381c29d56fa374",
     "58c79c5b7e16d0659826fba5035c546f5959e66073f2431118006131a00862c9", 4),
    ("minimax_h3_int8_i2v_official_ir_2k", "design-h3-light-ir2k-i2v-remote.json",
     "4c9a0e527dd600244aed14433b6df132dc3c610e1f2a0b4f8f2d1cb9875c3f4b",
     "edae5039c57732febfc59dba64b7ce6c26fa241a13b5671ad98d439559ef3e9b", 4),
    ("minimax_h3_int8_r2v_official_ir_2k", "design-h3-light-ir2k-r2v-remote.json",
     "69ebfb5dafd6715f028d14b19644ce219f7dedb0a714f734dadf8f9da996188c",
     "0be6f9c0c01fc56d6a745dfb920131be6c71e51875a9b22c82c0fba31b1097ee", 4),
    ("minimax_h3_int8_t2v", "design-h3-light-t2v-remote.json",
     "9553b5b803ffc8bdc4ee325cd2ce263a6f40029864a3cd95c8848ca8b1ee4c2d",
     "7b52a1e8189e6bd97e563c6db5afd19a9116b2b491b9c64c7bc5a87e6b58171f", 5),
    ("minimax_h3_int8_i2v", "design-h3-light-i2v-remote.json",
     "a964570f1cfd2e22f1440ec47c1f620a4c422287a3f39cea692fefc97de898ef",
     "4c31b7dc4e7ded9389e7bfd5f2ae4ac9d236f3fe2514cbb5c31d4b826deaa04f", 5),
    ("minimax_h3_int8_r2v", "design-h3-light-r2v-remote.json",
     "fb96d86ce934eb4718579cf7e607529edb5c7185c5cc442c3caa7351e962d85e",
     "847db34130fc5e61e13e754e4f8cc00fa11ec25c7d3c2607f01857311daf4354", 5),
    ("minimax_h3_bf16_t2v_official_ir_2k", "design-h3-full-ir2k-t2v-remote.json",
     "6472f732296215d1bfa9cfa388144f4c22a76ae97e7bf1a6a5861f389f6fb484",
     "cb960459187ddc1143a311313d7523e764623a3fa3743c833bc4254c6d88b5fa", 4),
    ("minimax_h3_bf16_i2v_official_ir_2k", "design-h3-full-ir2k-i2v-remote.json",
     "27e0a34d944f641f4867ed1bce8219f2aaa66670c1190363ea2c2ca5ae91cc8a",
     "9b46a0baf8c63fa34556eb0cf5289d92c8cfb9566db004ec82b64cfbea8d0c87", 4),
    ("minimax_h3_bf16_r2v_official_ir_2k", "design-h3-full-ir2k-r2v-remote.json",
     "1b27375f5b9796584617b553ffe0e7f77a5bd7842245e04e691f7db8f5b46907",
     "60cb4c0a4c51c1d8a32992e715ffbc8a6af7682743ae7175bafe60137a9fee30", 4),
    ("minimax_h3_bf16_t2v", "design-h3-full-t2v-remote.json",
     "261af022c04ff9794f8f207af34e49e09e5751b6543cf274d9f6a501680d69f7",
     "5c5af12f00c88dffd48e55ef78d79fc6f5ada36e0b8fd09c9fe515d64ac6296e", 5),
    ("minimax_h3_bf16_i2v", "design-h3-full-i2v-remote.json",
     "e8d248bf092ad907b2b01a5f89e1cdb9081a7596d89b9d43a9e72be49d10e4d6",
     "bd893e8e1f20d57b4e348cc7ff22fb955dfdf040ae7e718c8f1b53bf33930cd1", 5),
    ("minimax_h3_bf16_r2v", "design-h3-full-r2v-remote.json",
     "ee4ba024f7c8e54cff40ec2f298cffa41b86eb41bf7c8b6367df3f323abc044a",
     "88a096d8fccb7bf13e0a939c03b95bbd8daba5eb9b333268f05a2df4bc0437b0", 5),
    ("minimax_h3_bf16_t2v_fal_realism_lora", "design-h3-full-fal-lora-t2v-remote.json",
     "f9618c0a841c161d10731eae3e31e7d7fb2eacb832b9d13ee8838510ba34abe6",
     "01213c54c9380dee4d3826f4fff37934ae03b8991dca4f0a108f2948f756d53a", 5),
    ("minimax_h3_bf16_i2v_fal_realism_lora", "design-h3-full-fal-lora-i2v-remote.json",
     "405819189e50e8ac9b4d75e14afcdd89fd60444ff0e4957766a8312584a2d580",
     "63cdb0039993b25f117200ce1ee8c15de1390c98b0a81a2ecab70633ec9e2087", 5),
    ("minimax_h3_bf16_r2v_fal_realism_lora", "design-h3-full-fal-lora-r2v-remote.json",
     "b4cea4b49db2ba83a3b4cf5594200075a7a0460642a77d8f22bb23cfbbf88979",
     "51a256c3c825710c7906223f19e25234b05b9eb34e58c72d8f6ed6001687007c", 5),
)
H3_VARIANTS = {
    h3_template_id(row[0]): {
        "templateName": row[0], "filename": row[1], "officialSha256": row[2],
        "sourceSha256": row[3], "rootWidgets": row[4], "swapLoaders": True,
    }
    for row in H3_VARIANT_ROWS
}
MEDIA_VARIANT_ROWS = [
    ('audio_minimax_music_3', 'design-music3-t2music-remote.json',
     '16c23300a72739f91c2747dfdee4c8d817abe1c4ab7a73595d2570ef58721bfa', 8),
    ('image_qwen_image_2_1_t2i', 'design-qwen-image-2.1-t2i-remote.json',
     '3193ee63ff42d872408f5356c18b15c824d6dfda89f4b9a1817189ad04a58124', 18),
    ('image_qwen_image_2_1_image_edit', 'design-qwen-image-2.1-edit-remote.json',
     '2816d7e0f8278897bb90f9ac4ea8b4c59a62e2e083fc207240a71592f845cb7d', 20),
    ('image_qwen_image_2_1_turbo_t2i', 'design-qwen-image-2.1-turbo-t2i-remote.json',
     'd760b1cde8623ec11992014fb5929fe665897ec0c7e02febda36434695721e64', 15),
    ('image_qwen_image_2_1_turbo_image_edit', 'design-qwen-image-2.1-turbo-edit-remote.json',
     'a4d74e94ce82430608707404afa8977586cdc75b9e6f16cd3bd6f030d007c522', 18),
    ('image_qwen_image_2_1_t2i_bf16', 'design-qwen-image-2.1-bf16-t2i-remote.json',
     '8e49e86cfd6dc9cb4b3eeaefb2d070e9c08b7e18ddc92520b8649d5c5fcc8eab', 18),
    ('image_qwen_image_2_1_image_edit_bf16', 'design-qwen-image-2.1-bf16-edit-remote.json',
     'b51c0036d54f8afd63a2c21a8055b9aa4d38616390bb3b2b9d7c87e5f32f2875', 20),
    ('image_qwen_image_2_1_turbo_t2i_bf16', 'design-qwen-image-2.1-turbo-bf16-t2i-remote.json',
     '9811a2d6555e82f8ec3534d845698f9d92ce27ea16ede7a408006f82cd64983b', 15),
    ('image_qwen_image_2_1_turbo_image_edit_bf16', 'design-qwen-image-2.1-turbo-bf16-edit-remote.json',
     'a0b83ec2fcc004cb29029d600363ae8bc08edb05ea4c995b5b18d90b19136abf', 18),
    ('image_minimax_h3_image_t2i', 'design-h3-image-int8-t2i-remote.json',
     '4af66d02cc1c4f7dc2152a9af497b1a15330666b8fd7695b788096ee8c1d517e', 11),
    ('image_minimax_h3_image_edit', 'design-h3-image-int8-edit-remote.json',
     '1595ac2d86107fe74f2fd851eea9c8d93ce85f0dfa8301a59b0f5f9f987fe71c', None),
    ('image_minimax_h3_image_t2i_bf16', 'design-h3-image-bf16-t2i-remote.json',
     'd1f149bceb7874d8ad329722e742e05bb46016042365585c1fefbb272a4887d7', 11),
    ('image_minimax_h3_image_edit_bf16', 'design-h3-image-bf16-edit-remote.json',
     '3b33db17b4f5b18c9f41c5f9950d5c657aff6a033607847c6b897953721d7de2', None),
]
MEDIA_VARIANTS = {
    h3_template_id(row[0]): {
        "templateName": row[0], "filename": row[1], "officialSha256": row[2],
        "sourceSha256": row[2], "rootWidgets": row[3], "swapLoaders": False,
    }
    for row in MEDIA_VARIANT_ROWS
}
DESIGN_VARIANTS = {**H3_VARIANTS, **MEDIA_VARIANTS}
MEDIA_DEPENDENCIES = (
    ('diffusion_models', 'minimax_h3_image_pruned_bf16.safetensors'),
    ('diffusion_models', 'minimax_h3_image_pruned_int8_convrot.safetensors'),
    ('diffusion_models', 'minimax_music3_dit_fp16.safetensors'),
    ('diffusion_models', 'qwen_image_2.1_bf16.safetensors'),
    ('diffusion_models', 'qwen_image_2.1_int8_convrot.safetensors'),
    ('diffusion_models', 'qwen_image_2.1_turbo_bf16.safetensors'),
    ('diffusion_models', 'qwen_image_2.1_turbo_int8_convrot.safetensors'),
    ('text_encoders', 'minimax_music3_text_encoder_pruned_int8_convrot.safetensors'),
    ('text_encoders', 'qwen3.5_9b_bf16.safetensors'),
    ('text_encoders', 'qwen3.5_9b_qwen_image_2.1_pe_i2i.int8_convrot.safetensors'),
    ('text_encoders', 'qwen3.5_9b_qwen_image_2.1_pe_t2i.int8_convrot.safetensors'),
    ('text_encoders', 'qwen3.5_9b_w4a8_gptq.safetensors'),
    ('text_encoders', 'qwen3vl_32b_minimax_h3_bf16.safetensors'),
    ('text_encoders', 'qwen3vl_32b_minimax_h3_int8_convrot.safetensors'),
    ('text_encoders', 'qwen3vl_8b_bf16.safetensors'),
    ('text_encoders', 'qwen3vl_8b_int8_convrot.safetensors'),
    ('vae', 'minimax_h3_image_vae_fp16.safetensors'),
    ('vae', 'minimax_music3_dav.safetensors'),
    ('vae', 'qwen_image_2.1_vae_bf16.safetensors'),
)
H3_ALL_DEPENDENCIES = H3_OFFICIAL_DEPENDENCIES + (
    ("diffusion_models", "minimax_h3_fl2va_pruned_int8_convrot.safetensors"),
    ("diffusion_models", "minimax_h3_ref2va_bf16.safetensors"),
    ("diffusion_models", "minimax_h3_ref2va_pruned_int8_convrot.safetensors"),
    ("text_encoders", "qwen3vl_32b_minimax_h3_nvfp4_awq.safetensors"),
)
DESIGN_ALL_DEPENDENCIES = tuple(dict.fromkeys(H3_ALL_DEPENDENCIES + MEDIA_DEPENDENCIES))
H3_PREFLIGHT_DIRNAME = "h3-preflight-models"
H3_PREFLIGHT_MARKER = "libtv-h3-preflight-v1"
LOG_PATH = os.path.join(DEFAULT_DATA_DIR, "design-proxy.jsonl")
ev = shim.make_emitter(LOG_PATH, "design", "local.design.proxy")

# ---- ③ 段的证据（[帧]）与同类台账（[账]）------------------------------------
# 隧道里上游推的帧是唯一能看出「远端到底在算、在排队、还是已经报错」的证据。这里只观察：
# 转写的字节一个不改、不往上游发任何控制帧、不进路由表。扫描器复用 shim 的那一份
# （_ws_note），事件格式也复用（make_emitter）——格式只能有一套。
GEN_FILE = "design-generations.jsonl"
GEN_ACTIVE: dict = {}        # prompt_id -> {"at","upstream","sig","samples","node",...}
GEN_LOCK = threading.Lock()
# 收线后仍算「我们的」多久：同一条流上紧接着的 status / 迟到帧还要归属到我们这次
GEN_ATTR_TTL = 600.0
GEN_ATTR: dict = {}          # prompt_id → 归属过期时刻（GEN_ACTIVE 之外的那半张表）


class _Mine:
    """`shim._ws_note` 的归属视图：在飞的 + 刚收线还没过期的。"""

    def __contains__(self, pid: str) -> bool:
        return pid in GEN_ACTIVE or pid in GEN_ATTR

    def __bool__(self) -> bool:
        return True


def generations_path(data_dir: str) -> str:
    return os.path.join(os.path.abspath(os.path.expanduser(data_dir)), GEN_FILE)


def generation_append(data_dir: str, row: dict) -> None:
    """一次生成两行（submit / finish），观察层折叠它们算同类 p50/p90。

    追加 + 0600；写不进只说明少一条统计，绝不能影响转发。超过 256 KiB 就只留尾部，
    这文件是统计台账，不是全量历史。"""
    path = generations_path(data_dir)
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with GEN_LOCK:
            # 0600：台账里是工作流签名与 prompt_id，属主之外不该可读（与 router-routes.json 同一档）
            with os.fdopen(os.open(path, os.O_APPEND | os.O_CREAT | os.O_WRONLY, 0o600),
                           "a", encoding="utf-8") as fh:
                fh.write(json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n")
            os.chmod(path, 0o600)              # 早就存在、当年按 umask 落盘的那份也要收紧
            size = os.path.getsize(path)
            if size > 256 * 1024:
                with open(path, "rb") as src:
                    src.seek(max(0, size - 64 * 1024))
                    tail = src.read().split(b"\n")[1:]          # 丢掉可能被截断的首行
                _atomic_bytes(path, b"\n".join(tail) + b"\n")
    except OSError as exc:
        ev("generation.log_failed", {"err": f"{type(exc).__name__}: {exc}"}, "warn")


def _gen_finish(data_dir: str, pid: str, phase: str, extra=None) -> None:
    """收线：取回 submit 时的起点，落一行 finish（remote_s = 提交 → 远端推 node:null）。"""
    with GEN_LOCK:
        rec = GEN_ACTIVE.pop(pid, None)
        if rec is not None:
            # 收线不等于归属结束：同一条流上还可能紧接着推 status / 别的帧，
            # 立刻从归属表里删掉会把它们当成别人 job 的丢掉（实测就是少了那条 remote.status）
            GEN_ATTR[pid] = time.time() + GEN_ATTR_TTL
            while len(GEN_ATTR) > 64:
                GEN_ATTR.pop(next(iter(GEN_ATTR)), None)
    if rec is None:
        return
    row = {"ev": "finish", "promptId": pid, "phase": phase, "at": time.time(),
           "remote_s": round(time.time() - rec["at"], 1), "upstream": rec["upstream"],
           "sig": rec["sig"]}
    if rec.get("samples"):
        row["samples"] = rec["samples"]
    if rec.get("node"):
        row["node"] = rec["node"]
    for k, v in (extra or {}).items():
        row[k] = v
    generation_append(data_dir, row)
    ev("generation.finish", row)


def _gen_frame(data_dir: str, pid: str, name: str, data: dict) -> None:
    """_ws_note 的回调（归属之后、节流与去重之前）：更新在飞记录；收到收线/报错帧就落台账。"""
    if not pid:
        return
    done, err = False, ""
    with GEN_LOCK:
        rec = GEN_ACTIVE.get(pid)
        if rec is None:
            return
        if name == "progress":
            rec["samples"] = [data.get("value"), data.get("max")]
            if data.get("node") is not None:
                rec["node"] = str(data["node"])
        elif name == "executing":
            if data.get("node") is not None:
                rec["node"] = str(data["node"])
            else:
                done = True
        elif name == "execution_error":
            done = True
            err = str(data.get("exception_type") or data.get("node_type") or "")[:120]
    if done:
        _gen_finish(data_dir, pid, "error" if err else "executed",
                    {"err": err} if err else None)


def ws_seen(state_dir: str) -> dict:
    """一条上游连接的旁路状态；归属表 = 在飞的 + 刚收线的（`_Mine`）。"""
    return {"n": 0, "prog_at": 0.0, "node": None, "qr": None, "err": False, "via": "design-tunnel",
            "mine": _Mine() if state_dir else None,
            "on_frame": (lambda pid, name, data: _gen_frame(state_dir, pid, name, data))
                        if state_dir else None}


def ws_note(state_dir: str, seen: dict, chunk: bytes) -> None:
    """只读旁路：顺路读上游推的 progress / executing / status 帧（扫描器只有 shim 那一份）。

    先原样转写、再喂帧；三张 4090 共用，别人 job 的帧按 prompt_id 在扫描器里就被滤掉。
    旁路自己怎么坏都不许掀翻转发 → 异常一律吞成一条 WARN。"""
    try:
        shim._ws_note(chunk, seen, emit=ev, stats=None)
    except Exception as exc:
        ev("ws.note_failed", {"err": f"{type(exc).__name__}: {exc}"}, "warn")


def observe_prompt(data_dir: str, status: int, request_json, response, upstream: str):
    """POST /prompt 成功 = 一次生成的开始：记下 prompt_id + 工作流签名（同流同卡那套，
    判据只在 shim.workflow_signature 一处），落 submit 行，并把 prompt_id 交给 WS 旁路归属。"""
    if status >= 300 or not isinstance(response, dict):
        return None
    pid = str(response.get("prompt_id") or "")
    if not pid:
        return None
    sig = shim.workflow_signature(request_json or {})
    now = time.time()
    with GEN_LOCK:
        GEN_ATTR.pop(pid, None)                   # 同一个 prompt_id 重新提交（理论上不会）→ 重新计归属
        GEN_ACTIVE[pid] = {"at": now, "upstream": upstream, "sig": sig}
        while len(GEN_ACTIVE) > 32:                 # 帧永远不来时的兜底：丢最早绑的
            GEN_ACTIVE.pop(next(iter(GEN_ACTIVE)), None)
    row = {"ev": "submit", "promptId": pid, "at": now, "upstream": upstream, "sig": sig}
    if isinstance(response.get("number"), int):
        row["number"] = response["number"]
    generation_append(data_dir, row)
    ev("prompt.submitted", {"prompt_id": pid, "status": status, "upstream": upstream, "sig": sig,
                            "nodes": len(((request_json or {}).get("prompt") or {}))})
    return pid, sig


PROBE_PREFIX = "h3d-probe"      # 与通路 1 的 h3-probe 同一个规矩：永不进亲和表


def probe_generation(upstream, data_dir: str, prompt_id: str) -> None:
    """③ 段的第二条只读证据：浏览器那条 /ws 一断（换页、关标签、Design 自己收流）隧道旁路就没帧了。

    于是反代自己接一条 /ws 盯这次 prompt —— 规矩与通路 1 的探针同一条：握手后一个字节都不发、
    不进路由表（clientId 用 h3d-probe 前缀）、不重连、寿命/空闲/并发都有硬上限。
    扫描器、上限、事件格式仍只有 shim 那一份，这里只换落笔处（`emit=ev`）、不写它的 STATS
    （`stats=None`，两条通路不许共用同一个计数器），归属只认这一个 prompt_id。
    """
    shim._progress_probe(
        (upstream[0], int(upstream[1])), str(prompt_id),
        emit=ev, stats=None, prefix=PROBE_PREFIX, via="design-probe",
        on_frame=lambda pid, name, data: _gen_frame(data_dir, pid, name, data),
        mine={str(prompt_id): True})

HOP_HEADERS = {
    "connection", "keep-alive", "proxy-authenticate", "proxy-authorization",
    "te", "trailer", "trailers", "transfer-encoding", "upgrade", "host",
    "content-length", "accept-encoding", "date", "server",
}
CORS_HEADERS = {
    "access-control-allow-origin", "access-control-allow-credentials",
    "access-control-allow-methods", "access-control-allow-headers",
    "access-control-expose-headers", "access-control-max-age",
    "access-control-allow-private-network", "vary",
}


class DesignError(RuntimeError):
    pass


def atomic_json(path: str, value: dict) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".design-state-", dir=os.path.dirname(path))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(value, fh, ensure_ascii=False, indent=2)
            fh.write("\n")
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    finally:
        try:
            os.unlink(tmp)
        except OSError:
            pass


def read_json(path: str) -> dict:
    with open(path, encoding="utf-8") as fh:
        value = json.load(fh)
    if not isinstance(value, dict):
        raise ValueError(f"{path} 不是 JSON object")
    return value


def fetch_json(url: str, timeout: float = 30) -> dict:
    try:
        with urllib.request.urlopen(url, timeout=timeout) as response:
            value = json.loads(response.read())
    except (OSError, ValueError) as exc:
        raise DesignError(f"读取 JSON 失败 {url}: {exc}") from exc
    if not isinstance(value, dict):
        raise DesignError(f"{url} 没有返回 JSON object")
    return value


def json_document(value) -> dict:
    if isinstance(value, dict):
        return value
    if isinstance(value, str):
        return read_json(value)
    raise DesignError("JSON 文档必须是 object 或文件路径")


def featured_item(catalog: dict, workflow_id: str) -> dict:
    workflows = catalog.get("workflows")
    if workflows is None and catalog.get("id") == workflow_id:
        return catalog
    if not isinstance(workflows, list):
        raise DesignError("featured catalog 缺 workflows 数组")
    for item in workflows:
        if isinstance(item, dict) and item.get("id") == workflow_id:
            return item
    raise DesignError(f"featured catalog 缺 {workflow_id}")


def _localized(zh: dict, en: dict, key: str):
    values = {}
    if isinstance(zh.get(key), str) and zh[key]:
        values["zh"] = zh[key]
    if isinstance(en.get(key), str) and en[key]:
        values["en"] = en[key]
    return values or None


def official_h3_metadata(zh: dict, en: dict, workflow_id: str) -> dict:
    """把两种语言的 API 展示项还原成 installs 需要的 Apollo definition 快照。"""
    runtime_keys = {"installed", "selectable", "readiness", "dependencyAvailability",
                    "reason", "source", "name"}
    metadata = {key: value for key, value in en.items() if key not in runtime_keys}
    metadata["id"] = workflow_id
    for key in ("displayName", "shortDesc", "longDesc"):
        localized = _localized(zh, en, key)
        if not localized:
            raise DesignError(f"官方元数据缺 {key}")
        metadata[key] = localized

    ids = en.get("tagIds") or []
    en_tags, zh_tags = en.get("tags") or [], zh.get("tags") or []
    if not ids or len(ids) != len(en_tags) or len(zh_tags) != len(ids):
        raise DesignError("官方元数据 tags/tagIds 无法按中英文对齐")
    metadata["tags"] = []
    for index, tag_id in enumerate(ids):
        label = {"zh": zh_tags[index], "en": en_tags[index]}
        if not all(isinstance(value, str) and value for value in label.values()):
            raise DesignError("官方 tag 文案不完整")
        metadata["tags"].append({"id": tag_id, "label": label})

    zh_attributions = {item.get("id"): item for item in zh.get("attributions") or []
                       if isinstance(item, dict)}
    attributions = []
    for en_item in en.get("attributions") or []:
        if not isinstance(en_item, dict):
            continue
        item = dict(en_item)
        zh_item = zh_attributions.get(item.get("id")) or {}
        for key in ("name", "url"):
            localized = _localized(zh_item, item, key)
            if localized:
                item[key] = localized
        zh_licenses = {value.get("id"): value for value in zh_item.get("licenses") or []
                       if isinstance(value, dict)}
        licenses = []
        for en_license in item.get("licenses") or []:
            if not isinstance(en_license, dict):
                continue
            license_value = dict(en_license)
            zh_license = zh_licenses.get(license_value.get("id")) or {}
            for key in ("name", "notice", "acceptanceText"):
                localized = _localized(zh_license, license_value, key)
                if localized:
                    license_value[key] = localized
            licenses.append(license_value)
        if licenses:
            item["licenses"] = licenses
        attributions.append(item)
    metadata["attributions"] = attributions
    metadata.pop("tagIds", None)
    return metadata


def graph_sha256(graph: dict) -> str:
    raw = json.dumps(graph, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def h3_local_workflow_id(filename: str) -> str:
    digest = base64.urlsafe_b64encode(filename.encode("utf-8")).decode("ascii").rstrip("=")
    return "user:" + digest


def derive_h3_graph(official: dict, root_widgets: int = 5,
                    swap_loaders: bool = True) -> dict:
    """H3 视频替换 encoder；图片/音频可原样保留官方图。"""
    graph = copy_json(official.get("graph"))
    if not isinstance(graph, dict) or not isinstance(graph.get("nodes"), list):
        raise DesignError("官方详情缺 graph.nodes")
    subgraphs = (graph.get("definitions") or {}).get("subgraphs") or []
    if not isinstance(subgraphs, list):
        raise DesignError("官方 graph.definitions.subgraphs 不是数组")
    nodes = [node for subgraph in subgraphs for node in subgraph.get("nodes") or []]
    if not swap_loaders:
        if root_widgets is not None:
            subgraph_ids = {subgraph.get("id") for subgraph in subgraphs}
            roots = [node for node in graph["nodes"] if node.get("type") in subgraph_ids]
            if len(roots) != 1 or len(roots[0].get("widgets_values") or []) != root_widgets:
                raise DesignError(
                    f"官方根参数 subgraph 不是预期的 {root_widgets} widgets 布局，拒绝安装")
        return graph
    unet_swaps = {
        "minimax_h3_fl2va_bf16.safetensors":
            "minimax_h3_fl2va_pruned_int8_convrot.safetensors",
        "minimax_h3_fl2va_pruned_int8_convrot.safetensors":
            "minimax_h3_fl2va_pruned_int8_convrot.safetensors",
        "minimax_h3_ref2va_bf16.safetensors":
            "minimax_h3_ref2va_pruned_int8_convrot.safetensors",
        "minimax_h3_ref2va_pruned_int8_convrot.safetensors":
            "minimax_h3_ref2va_pruned_int8_convrot.safetensors",
    }
    clip_swaps = {
        "qwen3vl_32b_minimax_h3_bf16.safetensors":
            "qwen3vl_32b_minimax_h3_nvfp4_awq.safetensors",
        "qwen3vl_32b_minimax_h3_nvfp4_awq.safetensors":
            "qwen3vl_32b_minimax_h3_nvfp4_awq.safetensors",
    }
    for node_type, named_key, swaps in (("UNETLoader", "unet_name", unet_swaps),
                                     ("CLIPLoader", "clip_name", clip_swaps)):
        matches = [node for node in nodes if node.get("type") == node_type]
        if len(matches) != 1:
            raise DesignError(f"官方图中 {node_type} 匹配数={len(matches)}，拒绝派生")
        node = matches[0]
        widgets = node.get("widgets_values")
        if not isinstance(widgets, list) or not widgets or widgets[0] not in swaps:
            raise DesignError(f"节点 {node.get('id')} 不是预期的 {node_type}：{widgets!r}")
        widgets[0] = swaps[widgets[0]]
        named = node.get("widgets_values_named")
        if isinstance(named, dict) and named_key in named:
            named[named_key] = widgets[0]

    subgraph_ids = {subgraph.get("id") for subgraph in subgraphs}
    roots = [node for node in graph["nodes"] if node.get("type") in subgraph_ids]
    if len(roots) != 1 or len(roots[0].get("widgets_values") or []) != root_widgets:
        raise DesignError(
            f"官方根参数 subgraph 不是预期的 {root_widgets} widgets 布局，拒绝派生")
    return graph


def copy_json(value):
    return json.loads(json.dumps(value, ensure_ascii=False))


def h3_data_dir(data_dir: str) -> str:
    return os.path.abspath(os.path.expanduser(data_dir))


def h3_paths(data_dir: str, filename: str) -> dict:
    data_dir = h3_data_dir(data_dir)
    return {
        "dataDir": data_dir,
        "workflowPath": os.path.join(
            data_dir, "userdata", "user", "default", "workflows", filename),
        "installsPath": os.path.join(data_dir, "featured-workflow-installs.json"),
        "localWorkflowId": h3_local_workflow_id(filename),
    }


def enable_h3_workflow(data_dir: str, workflow_id: str, official: dict, zh: dict, en: dict,
                       apply: bool, expected_official_sha: str, expected_source_sha: str,
                       filename: str, root_widgets: int = 5,
                       swap_loaders: bool = True) -> dict:
    paths = h3_paths(data_dir, filename)
    official_hash = graph_sha256(official["graph"])
    if official_hash != expected_official_sha:
        raise DesignError(f"官方图 sha={official_hash}，预期 {expected_official_sha}；拒绝未知版本")
    if official.get("id") != workflow_id:
        raise DesignError(f"官方详情 id={official.get('id')!r}，不是 {workflow_id}")
    if official.get("source_sha256") not in (None, official_hash):
        raise DesignError("官方详情 source_sha256 与 graph 重算结果不一致")

    graph = derive_h3_graph(official, root_widgets, swap_loaders)
    derived_hash = graph_sha256(graph)
    metadata = official_h3_metadata(zh, en, workflow_id)
    entry = {
        "local_workflow_id": paths["localWorkflowId"],
        "metadata": metadata,
        "graph_sha256": derived_hash,
        "source_sha256": expected_source_sha,
    }

    workflow_exists = os.path.isfile(paths["workflowPath"])
    if workflow_exists:
        try:
            current_graph = read_json(paths["workflowPath"])
        except (OSError, ValueError) as exc:
            raise DesignError(f"已有派生工作流不可读，拒绝覆盖：{exc}") from exc
        if current_graph != graph:
            raise DesignError(
                f"{paths['workflowPath']} 已存在且内容不同；拒绝覆盖用户工作流")

    installs = {}
    if os.path.isfile(paths["installsPath"]):
        installs = read_json(paths["installsPath"])
    previous = installs.get(workflow_id)
    if (isinstance(previous, dict)
            and previous.get("local_workflow_id") not in (None, paths["localWorkflowId"])):
        raise DesignError("目标 template 已映射到其他本地工作流；拒绝覆盖")
    install_changed = previous != entry
    changed = not workflow_exists or install_changed

    loader_models = {}
    for subgraph in graph.get("definitions", {}).get("subgraphs", []) or []:
        for node in subgraph.get("nodes") or []:
            if node.get("type") in ("UNETLoader", "CLIPLoader"):
                loader_models[str(node.get("id"))] = (node.get("widgets_values") or [None])[0]
    result = {
        **paths, "workflowId": workflow_id,
        "officialGraphSha256": official_hash, "graphSha256": derived_hash,
        "sourceSha256": expected_source_sha, "changed": changed,
        "workflowExists": workflow_exists, "installChanged": install_changed,
        "applied": bool(apply and changed), "modelSwaps": loader_models,
        "note": "install 只代表工作流映射；额外 LoRA 等依赖仍需单独确认。",
    }
    if not apply or not changed:
        return result

    # 先落工作流，再更新映射；映射失败时最多留下一个未被引用的新文件。
    atomic_json(paths["workflowPath"], graph)
    installs[workflow_id] = entry
    atomic_json(paths["installsPath"], installs)
    result["applied"] = True
    return result


def h3_workflow_status(data_dir: str, workflow_id: str, filename: str,
                       include_preflight: bool = True) -> dict:
    paths = h3_paths(data_dir, filename)
    result = {**paths, "workflowId": workflow_id,
              "mapped": False, "mappingValid": False, "workflowExists": False,
              "graphMatches": False, "graphSha256": None}
    if include_preflight:
        result["preflight"] = h3_preflight_status(data_dir)
    try:
        installs = read_json(paths["installsPath"])
        entry = installs.get(workflow_id)
    except FileNotFoundError:
        entry = None
    except (OSError, ValueError) as exc:
        result["installsError"] = str(exc)
        return result
    if isinstance(entry, dict):
        result["mapped"] = entry.get("local_workflow_id") == paths["localWorkflowId"]
        result["mappingValid"] = bool(
            result["mapped"] and entry.get("graph_sha256") and entry.get("source_sha256"))
        result["registeredGraphSha256"] = entry.get("graph_sha256")
        result["sourceSha256"] = entry.get("source_sha256")
    if os.path.isfile(paths["workflowPath"]):
        result["workflowExists"] = True
        try:
            graph = read_json(paths["workflowPath"])
            result["graphSha256"] = graph_sha256(graph)
            result["graphMatches"] = (
                isinstance(entry, dict)
                and result["graphSha256"] == entry.get("graph_sha256"))
        except (OSError, ValueError) as exc:
            result["workflowError"] = str(exc)
    return result


def disable_h3_workflow(data_dir: str, workflow_id: str, filename: str,
                        apply: bool = False) -> dict:
    paths = h3_paths(data_dir, filename)
    if not os.path.isfile(paths["installsPath"]):
        return {**paths, "workflowId": workflow_id,
                "removed": False, "reason": "installs 文件不存在"}
    installs = read_json(paths["installsPath"])
    entry = installs.get(workflow_id)
    if entry is None:
        return {**paths, "workflowId": workflow_id,
                "removed": False, "reason": "没有自有 template 映射"}
    if not isinstance(entry, dict) or entry.get("local_workflow_id") != paths["localWorkflowId"]:
        raise DesignError("目标 template 不是由本实现映射；拒绝删除")
    if apply:
        installs.pop(workflow_id, None)
        atomic_json(paths["installsPath"], installs)
    return {**paths, "workflowId": workflow_id, "removed": True, "applied": apply,
            "workflowKept": paths["workflowPath"]}


def _atomic_bytes(path: str, value: bytes) -> None:
    directory = os.path.dirname(path)
    os.makedirs(directory, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".design-preflight-", dir=directory)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(value)
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    finally:
        try:
            os.unlink(tmp)
        except OSError:
            pass


def preflight_model_root(data_dir: str) -> str:
    return os.path.join(h3_data_dir(data_dir), H3_PREFLIGHT_DIRNAME)


def preflight_placeholder_bytes() -> bytes:
    header = {
        "__metadata__": {
            "libtv_h3_preflight": H3_PREFLIGHT_MARKER,
            "notice": "Desktop dependency check only; these are not model weights.",
        },
        "preflight_only": {"dtype": "F32", "shape": [1], "data_offsets": [0, 4]},
    }
    raw = json.dumps(header, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    raw += b" " * (-len(raw) % 8)
    return struct.pack("<Q", len(raw)) + raw + b"\0\0\0\0"


def preflight_marker(path: str) -> str | None:
    """只读 header；带我方 marker 才允许 disable 删除。"""
    try:
        with open(path, "rb") as fh:
            length_raw = fh.read(8)
            if len(length_raw) != 8:
                return None
            header_len = struct.unpack("<Q", length_raw)[0]
            if header_len > 1024 * 1024:
                return None
            header = json.loads(fh.read(header_len))
    except (OSError, ValueError, struct.error):
        return None
    metadata = header.get("__metadata__") if isinstance(header, dict) else None
    if not isinstance(metadata, dict):
        return None
    value = metadata.get("libtv_h3_preflight")
    return value if value == H3_PREFLIGHT_MARKER else None


def _read_preflight_config(data_dir: str) -> tuple[str, dict]:
    path = os.path.join(h3_data_dir(data_dir), "model-paths.json")
    config = read_json(path)
    directories = config.get("directories")
    if (config.get("schemaVersion") != 1 or not isinstance(directories, list)
            or not all(isinstance(item, str) and os.path.isabs(item) for item in directories)):
        raise DesignError(f"{path} 不是受支持的 schemaVersion=1/directories 配置；拒绝修改")
    return path, config


def _preflight_files(root: str) -> list[dict]:
    files = []
    for directory, name in DESIGN_ALL_DEPENDENCIES:
        path = os.path.join(root, directory, name)
        state = "missing"
        if os.path.isfile(path):
            state = "ours" if preflight_marker(path) else "preexisting"
        files.append({"directory": directory, "name": name, "path": path, "state": state})
    return files


def h3_preflight_status(data_dir: str) -> dict:
    root = preflight_model_root(data_dir)
    result = {"root": root, "configured": False, "files": _preflight_files(root)}
    try:
        path, config = _read_preflight_config(data_dir)
        result["modelPathsPath"] = path
        result["configured"] = root in config["directories"]
        result["activeDirectory"] = config.get("activeDirectory")
    except FileNotFoundError:
        result["modelPathsError"] = "model-paths.json 不存在"
    except (OSError, ValueError, DesignError) as exc:
        result["modelPathsError"] = str(exc)
    return result


def enable_h3_preflight(data_dir: str, apply: bool) -> dict:
    data_dir = h3_data_dir(data_dir)
    path, config = _read_preflight_config(data_dir)
    root = preflight_model_root(data_dir)
    if os.path.islink(root):
        raise DesignError(f"预检根目录是符号链接，拒绝写入：{root}")
    files = _preflight_files(root)
    needs_write = [item["path"] for item in files if item["state"] == "missing"]
    path_needed = root not in config["directories"]
    changed = bool(needs_write or path_needed)
    result = {"dataDir": data_dir, "root": root, "modelPathsPath": path,
              "backupPath": path + ".libtv-h3-preflight-backup",
              "files": files, "wouldWrite": needs_write, "pathNeeded": path_needed,
              "changed": changed, "applied": False,
              "warning": "仅用于桌面文件存在/结构预检，不是真实模型权重。"}
    if not apply or not changed:
        return result

    payload = preflight_placeholder_bytes()
    for target in needs_write:
        _atomic_bytes(target, payload)
    if path_needed:
        backup = result["backupPath"]
        if not os.path.exists(backup):
            with open(path, "rb") as fh:
                _atomic_bytes(backup, fh.read())
        config["directories"].append(root)
        atomic_json(path, config)
    result["applied"] = True
    result["files"] = _preflight_files(root)
    return result


def disable_h3_preflight(data_dir: str, apply: bool) -> dict:
    data_dir = h3_data_dir(data_dir)
    root = preflight_model_root(data_dir)
    path = os.path.join(data_dir, "model-paths.json")
    config = None
    path_needed = False
    if os.path.isfile(path):
        path, config = _read_preflight_config(data_dir)
        if config.get("activeDirectory") == root:
            raise DesignError("activeDirectory 正指向预检目录；请先在 Design 设置中改回真实模型目录")
        path_needed = root in config["directories"]
    files = _preflight_files(root)
    removable = [item["path"] for item in files if item["state"] == "ours"]
    kept = [item["path"] for item in files if item["state"] == "preexisting"]
    result = {"root": root, "modelPathsPath": path, "pathConfigured": path_needed,
              "wouldRemove": removable, "preexistingKept": kept,
              "changed": bool(path_needed or removable), "applied": False}
    if not apply:
        return result

    if path_needed:
        config["directories"] = [item for item in config["directories"] if item != root]
        atomic_json(path, config)
    removed = []
    for target in removable:
        try:
            os.unlink(target)
            removed.append(target)
        except FileNotFoundError:
            pass
    for directory in sorted({os.path.dirname(item["path"]) for item in files}, reverse=True):
        try:
            os.rmdir(directory)
        except OSError:
            pass
    try:
        os.rmdir(root)
    except OSError:
        pass
    result["removedFiles"] = removed
    result["applied"] = True
    return result


def default_target() -> str:
    if sys.platform == "darwin":
        return "darwin-arm64" if platform.machine().lower() in ("arm64", "aarch64") else "darwin-x64"
    if sys.platform == "win32":
        raise DesignError("Windows 请用 --bundle-target 显式指定 CUDA 目标")
    raise DesignError(f"不支持的平台 {sys.platform}，请用 --bundle-target 指定")


def bundle_identity(plugin_dir: str, target: str) -> dict:
    manifest = read_json(os.path.join(plugin_dir, "hub", "backend-bundle.json"))
    info = (manifest.get("targets") or {}).get(target)
    if not isinstance(info, dict) or not isinstance(info.get("bundle"), dict):
        raise DesignError(f"backend-bundle.json 没有可用 target {target}")
    bundle = info["bundle"]
    for key in ("version", "buildId"):
        if not bundle.get(key):
            raise DesignError(f"bundle 缺 {key}")
    return bundle


def backend_directory(version: str, build_id: str, target: str) -> str:
    identity = f"{version}\0{build_id}\0{target}".encode("utf-8")
    digest = hashlib.sha256(identity).digest()[:4]
    return "b" + base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")


def resolve_install_root(data_dir: str, install_dir: str = "") -> str:
    return os.path.abspath(os.path.expanduser(install_dir or data_dir))


def prepare_state(data_dir: str, install_dir: str, plugin_dir: str, target: str) -> dict:
    """伪造 B5 安装态；只在 current.json 不存在时创建，不覆盖真实后端。"""
    data_dir = os.path.abspath(os.path.expanduser(data_dir))
    root = resolve_install_root(data_dir, install_dir)
    bundle = bundle_identity(plugin_dir, target)
    version, build_id = str(bundle["version"]), str(bundle["buildId"])
    directory = backend_directory(version, build_id, target)
    backend_root = os.path.join(root, "backend")
    version_dir = os.path.join(backend_root, directory)
    current_path = os.path.join(backend_root, "current.json")
    ready_path = os.path.join(version_dir, ".ready")
    created = False

    if os.path.isfile(current_path):
        current = read_json(current_path)
        actual = (str(current.get("version")), str(current.get("target", "legacy")),
                  str(current.get("buildId", "legacy")))
        if actual != (version, target, build_id):
            raise DesignError(
                f"已有安装态与当前 bundle 不一致：current={actual}，"
                f"bundle={(version, target, build_id)}；拒绝覆盖 {current_path}")
        directory = str(current.get("directory") or directory)
        ready_path = os.path.join(backend_root, directory, ".ready")
        if not os.path.isfile(ready_path) and current.get("managedBy") != MARKER:
            raise DesignError(f"真实安装缺 {ready_path}；拒绝把残缺安装伪造成 alreadyInstalled")
    else:
        if os.path.isdir(version_dir) and os.listdir(version_dir):
            raise DesignError(f"{version_dir} 非空但没有 current.json；可能是未完成安装，拒绝接管")
        created = True

    os.makedirs(os.path.join(root, "userdata"), exist_ok=True)
    for sub in ("custom_nodes", "models", "input", "output", "temp", "user"):
        os.makedirs(os.path.join(root, "userdata", sub), exist_ok=True)
    os.makedirs(os.path.dirname(ready_path), exist_ok=True)
    if not os.path.isfile(ready_path):
        with open(ready_path, "w", encoding="utf-8") as fh:
            fh.write(str(time.time()) + "\n")
    if created:
        atomic_json(current_path, {
            "version": version,
            "target": target,
            "buildId": build_id,
            "directory": directory,
            "launchArgs": bundle.get("launchArgs") or [],
            "managedBy": MARKER,
        })
    return {"dataDir": data_dir, "installDir": root, "userdata": os.path.join(root, "userdata"),
            "currentPath": current_path, "readyPath": ready_path,
            "backendStatePath": os.path.join(data_dir, "backend-state.json"),
            "version": version, "target": target, "buildId": build_id,
            "directory": directory, "created": created}


def write_backend_state(info: dict, pid: int, port: int) -> None:
    path = info["backendStatePath"]
    if os.path.isfile(path):
        try:
            previous = read_json(path)
        except (OSError, ValueError):
            previous = {}
        if previous.get("managedBy") != MARKER:
            backup = path + BACKUP_SUFFIX
            if not os.path.exists(backup):
                try:
                    with open(path, "rb") as src, open(backup, "wb") as dst:
                        dst.write(src.read())
                    os.chmod(backup, 0o600)
                except OSError as exc:
                    raise DesignError(f"备份原 backend-state 失败：{exc}") from exc
    atomic_json(path, {
        "pid": pid, "port": port, "version": info["version"], "target": info["target"],
        "buildId": info["buildId"], "installDir": info["installDir"],
        "backendDirectory": info["directory"], "startedAt": time.time(),
        "managedBy": MARKER,
    })


def restore_backend_state(data_dir: str) -> str:
    path = os.path.join(os.path.abspath(os.path.expanduser(data_dir)), "backend-state.json")
    try:
        state = read_json(path)
    except FileNotFoundError:
        return "absent"
    except (OSError, ValueError):
        return "invalid-left-untouched"
    if state.get("managedBy") != MARKER:
        return "untouched"
    backup = path + BACKUP_SUFFIX
    if os.path.isfile(backup):
        os.replace(backup, path)
        return "restored-backup"
    try:
        os.unlink(path)
    except FileNotFoundError:
        pass
    return "removed"


def purge_prepared_state(data_dir: str, install_dir: str = "") -> dict:
    """只删本实现创建的 current/.ready；绝不删除 userdata 或真实安装。"""
    data_dir = os.path.abspath(os.path.expanduser(data_dir))
    root = resolve_install_root(data_dir, install_dir)
    current_path = os.path.join(root, "backend", "current.json")
    try:
        current = read_json(current_path)
    except (OSError, ValueError) as exc:
        return {"current": "missing-or-invalid", "detail": str(exc)}
    if current.get("managedBy") != MARKER:
        return {"current": "not-created-by-proxy", "path": current_path}
    directory = str(current.get("directory") or current.get("version") or "")
    ready = os.path.join(root, "backend", directory, ".ready")
    removed = []
    for path in (current_path, ready):
        try:
            os.unlink(path)
            removed.append(path)
        except FileNotFoundError:
            pass
    version_dir = os.path.dirname(ready)
    try:
        os.rmdir(version_dir)
        removed.append(version_dir)
    except OSError:
        pass
    return {"removed": removed, "userdataKept": os.path.join(root, "userdata")}


def rewrite_system_stats(body: bytes, userdata: str, port: int,
                         upstreams: list[tuple[str, int]] | None = None) -> bytes:
    data = json.loads(body)
    system = data.setdefault("system", {})
    argv = list(system.get("argv") or [])
    value = os.path.abspath(userdata)
    for flag in ("--base-directory", "--port"):
        if flag in argv:
            index = argv.index(flag)
            if index + 1 < len(argv):
                argv[index + 1] = value if flag == "--base-directory" else str(port)
            else:
                argv.append(value if flag == "--base-directory" else str(port))
        elif flag == "--base-directory":
            argv.extend([flag, value])
        else:
            argv.extend([flag, str(port)])
    # 远端自报的另一个物理入口（10.203.3.52 / 121.17.49.99 是同一批实例的两个口）也要换成
    # 我们实际在连的那个：Design 内置 agent 读的就是这份 argv，留着别的地址会把它带去探
    # 一条已经不通的链路、误诊成「代理断开」。
    hosts = set(LINK_HOSTS)
    cur_host = upstreams[0][0] if upstreams else ""
    if cur_host not in hosts:
        cur_host = ""          # --upstream 指了第三方地址时不动 argv，别拿我们的地址去换
    if cur_host:
        for other in (h for h in hosts if h != cur_host):
            argv = [a.replace(other, cur_host) if isinstance(a, str) and other in a
                    else a for a in argv]
    system["argv"] = argv
    return json.dumps(data, ensure_ascii=False).encode("utf-8")


STATS_TTL_SECONDS = 5.0
STATS_FETCH_TIMEOUT = 8.0


class StaticCache:
    """compile 期的静态件（`/extensions/*`、`/scripts/*`）在本地留一份。

    判据只看「同一实例、同一路径、GET、200、无编码、体积在上限内、未过 TTL」——
    文件内容跟着远端安装走，安装变了 bundle drift 会报警、重启即清空，不做 HTTP 语义的
    条件请求（headless 前端本来也不发 If-None-Match 之外的东西）。
    """

    def __init__(self, ttl: float = STATIC_CACHE_TTL, max_item: int = STATIC_CACHE_MAX_ITEM,
                 max_bytes: int = STATIC_CACHE_MAX_BYTES,
                 max_entries: int = STATIC_CACHE_MAX_ENTRIES):
        self.ttl, self.max_item, self.max_bytes = ttl, max_item, max_bytes
        self.max_entries = max_entries
        self.lock = threading.Lock()
        self.items: "collections.OrderedDict[tuple[int, str], tuple[float, list, bytes]]" = (
            collections.OrderedDict())
        self.bytes = 0
        self.hits = self.misses = self.stores = self.evictions = 0
        self.last_emit = 0.0

    @staticmethod
    def cacheable(method: str, route_path: str) -> bool:
        """route_path 已剥掉 `/api` 前缀；内容寻址的 subgraph 用原始 path 再判一次。"""
        if method != "GET" or "?" in route_path:
            return False
        if any(route_path.startswith(p) for p in STATIC_CACHE_PREFIXES):
            return True
        return any(STATIC_CACHE_ADDRESSED.match(p) for p in (route_path, "/api" + route_path))

    def get(self, key: tuple[int, str], now: float | None = None):
        now = time.time() if now is None else now
        with self.lock:
            row = self.items.get(key)
            if row is None:
                self.misses += 1
                return None
            stored, headers, body = row
            if now - stored > self.ttl:
                self.items.pop(key, None)
                self.bytes -= len(body)
                self.evictions += 1
                self.misses += 1
                return None
            self.items.move_to_end(key)
            self.hits += 1
            return headers, body

    def body_size(self, resp) -> int | None:
        """能整块读进内存就返回长度；流式/chunked/带编码的一律不缓存（不猜远端行为）。"""
        if resp.status != 200:
            return None
        enc = (resp.getheader("Content-Encoding") or "").strip().lower()
        if enc not in ("", "identity"):
            return None
        raw = resp.getheader("Content-Length")
        try:
            size = int(raw) if raw is not None else -1
        except ValueError:
            return None
        if size < 0 or size > self.max_item:
            return None
        return size

    def put(self, key: tuple[int, str], headers: list, body: bytes,
            now: float | None = None) -> None:
        now = time.time() if now is None else now
        if len(body) > self.max_item:
            return
        with self.lock:
            old = self.items.pop(key, None)
            if old is not None:
                self.bytes -= len(old[2])
            self.items[key] = (now, headers, body)
            self.bytes += len(body)
            self.stores += 1
            while (self.items and (self.bytes > self.max_bytes
                                   or len(self.items) > self.max_entries)):
                _, (_, _, dropped) = self.items.popitem(last=False)
                self.bytes -= len(dropped)
                self.evictions += 1

    def snapshot(self) -> dict:
        with self.lock:
            return {"hits": self.hits, "misses": self.misses, "stores": self.stores,
                    "evictions": self.evictions, "entries": len(self.items),
                    "bytes": self.bytes, "maxBytes": self.max_bytes,
                    "ttlSecs": int(self.ttl)}

    def maybe_emit(self, now: float | None = None) -> None:
        """低频汇总，别让每个静态件都写一行事件把观察层淹了。"""
        now = time.time() if now is None else now
        with self.lock:
            if now - self.last_emit < STATIC_CACHE_EVENT_SECS:
                return
            if not (self.hits or self.misses or self.stores):
                return
            self.last_emit = now
        ev("static.cache", self.snapshot(), "info")


class SystemStatsCache:
    """最后成功的 stats 立即可用；过期后后台刷新，冷启动并行取最快实例。"""

    def __init__(self, upstreams: list[tuple[str, int]], userdata: str, port: int = 18188,
                 state_dir: str | None = None):
        self.upstreams = upstreams
        self.userdata = userdata
        self.port = port
        self.cache_path = (os.path.join(state_dir, "system-stats-cache.json")
                           if state_dir else None)
        self.lock = threading.Lock()
        self.cold_lock = threading.Lock()
        self.body: bytes | None = None
        self.upstream: str | None = None
        self.fetched_at = 0.0
        self.last_attempt = 0.0
        self.refreshing = False
        self._load()

    def _load(self) -> None:
        if not self.cache_path or not os.path.isfile(self.cache_path):
            return
        try:
            saved = read_json(self.cache_path)
            if not isinstance(saved, dict) or saved.get("version") != 1:
                return
            raw_body = saved["body"]
            upstream = saved["upstream"]
            if not isinstance(raw_body, str) or not isinstance(upstream, str) or not upstream:
                return
            body = raw_body.encode("utf-8")
            if not body:
                return
        except (OSError, ValueError, KeyError, TypeError):
            return
        self.body = body
        self.upstream = upstream
        self.fetched_at = time.monotonic() - STATS_TTL_SECONDS - 1
        self.last_attempt = self.fetched_at

    def snapshot(self):
        with self.lock:
            if self.body is None:
                return None
            now = time.monotonic()
            fresh = now - self.fetched_at < STATS_TTL_SECONDS
            refresh = False
            if (not fresh and not self.refreshing
                    and now - self.last_attempt >= STATS_TTL_SECONDS):
                self.refreshing = True
                self.last_attempt = now
                refresh = True
            return self.body, self.upstream, "fresh" if fresh else "stale", refresh

    def store(self, body: bytes, upstream: str) -> None:
        with self.lock:
            self.body = body
            self.upstream = upstream
            self.fetched_at = time.monotonic()
            self.refreshing = False
        if self.cache_path:
            try:
                atomic_json(self.cache_path, {
                    "version": 1, "savedAt": time.time(), "upstream": upstream,
                    "body": body.decode("utf-8"),
                })
            except (OSError, ValueError):
                pass

    def refresh_failed(self) -> None:
        with self.lock:
            self.refreshing = False

    def _fetch_one(self, idx: int) -> tuple[bytes, str]:
        host, port = self.upstreams[idx]
        conn = http.client.HTTPConnection(host, port, timeout=STATS_FETCH_TIMEOUT)
        try:
            conn.request("GET", "/system_stats", headers={"Accept": "application/json"})
            resp = conn.getresponse()
            data = resp.read()
            if resp.status != 200:
                raise ValueError(f"upstream status {resp.status}")
            body = rewrite_system_stats(data, self.userdata, self.port, self.upstreams)
            return body, f"{host}:{port}"
        finally:
            conn.close()

    def fetch(self):
        results: queue.Queue = queue.Queue()

        def worker(idx: int) -> None:
            try:
                results.put((True, self._fetch_one(idx)))
            except Exception as exc:
                results.put((False, str(exc)))

        for idx in range(len(self.upstreams)):
            threading.Thread(target=worker, args=(idx,), daemon=True).start()
        deadline = time.monotonic() + STATS_FETCH_TIMEOUT
        for _ in self.upstreams:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            try:
                ok, payload = results.get(timeout=remaining)
            except queue.Empty:
                break
            if ok:
                return payload
        return None

    def refresh(self) -> None:
        result = self.fetch()
        if result is None:
            self.refresh_failed()
        else:
            self.store(*result)

    def ensure(self):
        snap = self.snapshot()
        if snap is not None:
            return snap
        with self.cold_lock:
            snap = self.snapshot()
            if snap is not None:
                return snap
            with self.lock:
                # 首个请求失败后，后续等待者共享这次退避，别串行各抓一轮。
                if (self.last_attempt > 0.0
                        and time.monotonic() - self.last_attempt < STATS_TTL_SECONDS):
                    return None
                self.last_attempt = time.monotonic()
            result = self.fetch()
            if result is not None:
                self.store(*result)
            return self.snapshot()


def parse_addr(value: str) -> tuple[str, int]:
    host, _, port = value.rpartition(":")
    if not host or not port:
        raise DesignError(f"上游必须是 host:port：{value}")
    return host, int(port)


MEDIA_LOADER_INPUTS = {
    "LoadImage": ("image",),
    "LoadVideo": ("file", "video"),
    "LoadAudio": ("audio", "file"),
}


def prompt_media_refs(request_json) -> list[str]:
    """返回 prompt 中引用的 input 相对路径；远端已有的文件可忽略本地副本。"""
    if not isinstance(request_json, dict):
        return []
    prompt = request_json.get("prompt")
    if not isinstance(prompt, dict):
        return []
    refs: list[str] = []
    seen: set[str] = set()
    for node in prompt.values():
        if not isinstance(node, dict):
            continue
        keys = MEDIA_LOADER_INPUTS.get(node.get("class_type"))
        if not keys:
            continue
        inputs = node.get("inputs")
        if not isinstance(inputs, dict):
            continue
        for key in keys:
            value = inputs.get(key)
            if not isinstance(value, str) or not value:
                continue
            match = re.match(r"^(.*) \[(input|output|temp)\]$", value)
            if match:
                if match.group(2) != "input":
                    continue
                value = match.group(1)
            value = value.replace("\\", "/")
            if not value or value.startswith("/") or ".." in value.split("/"):
                continue
            if value in seen:
                continue
            seen.add(value)
            refs.append(value)
    return refs


def local_media_path(userdata: str, ref: str) -> str:
    root = os.path.realpath(os.path.join(userdata, "input"))
    path = os.path.realpath(os.path.join(root, *ref.split("/")))
    try:
        inside = os.path.commonpath((root, path)) == root
    except ValueError:
        inside = False
    return path if inside and os.path.isfile(path) else ""


class Router:
    """client/prompt/file 到固定上游的映射，可原子恢复到同一组上游。"""

    def __init__(self, upstreams: list[tuple[str, int]], state_dir: str | None = None):
        if not upstreams:
            raise DesignError("至少需要一个上游")
        self.upstreams = upstreams
        self.lock = threading.RLock()
        self.clients: dict[str, int] = {}
        self.prompts: dict[str, int] = {}
        self.files: dict[tuple[str, str, str], int] = {}
        self.file_prompts: dict[tuple[str, str, str], set[str]] = {}
        self.names: dict[str, int] = {}
        self.rr = 0
        self.last: int | None = None
        self.state_dir = state_dir or ""
        self.state_path = os.path.join(state_dir, "router-routes.json") if state_dir else ""
        self._load()

    def _upstream_names(self) -> list[str]:
        return [f"{host}:{port}" for host, port in self.upstreams]

    def _valid_index(self, value) -> bool:
        return isinstance(value, int) and not isinstance(value, bool) and 0 <= value < len(self.upstreams)

    def _load(self) -> None:
        if not self.state_path or not os.path.exists(self.state_path):
            return
        try:
            data = read_json(self.state_path)
        except (OSError, ValueError):
            return
        if not isinstance(data, dict):
            return
        if data.get("version") != 1 or data.get("upstreams") != self._upstream_names():
            return

        def mapping(name: str) -> dict[str, int]:
            raw = data.get(name)
            if not isinstance(raw, dict):
                return {}
            return {key: value for key, value in raw.items()
                    if isinstance(key, str) and self._valid_index(value)}

        clients = mapping("clients")
        prompts = mapping("prompts")
        names = mapping("names")
        files = {}
        raw_files = data.get("files")
        if isinstance(raw_files, list):
            for item in raw_files:
                if (isinstance(item, list) and len(item) == 4
                        and all(isinstance(part, str) for part in item[:3])
                        and self._valid_index(item[3])):
                    files[(item[0], item[1], item[2])] = item[3]
        rr = data.get("rr")
        last = data.get("last")
        self.clients = clients
        self.prompts = prompts
        self.names = names
        self.files = files
        if isinstance(rr, int) and not isinstance(rr, bool) and rr >= 0:
            self.rr = rr
        if self._valid_index(last):
            self.last = last

    def _save_locked(self) -> None:
        if not self.state_path:
            return
        value = {
            "version": 1,
            "savedAt": int(time.time() * 1000),
            "upstreams": self._upstream_names(),
            "clients": self.clients,
            "prompts": self.prompts,
            "files": [[kind, subfolder, name, idx]
                      for (kind, subfolder, name), idx in self.files.items()],
            "names": self.names,
            "rr": self.rr,
            "last": self.last,
        }
        try:
            atomic_json(self.state_path, value)
        except (OSError, ValueError):
            pass

    def _next(self) -> int:
        index = self.rr % len(self.upstreams)
        self.rr += 1
        self.last = index
        return index

    @staticmethod
    def _client(query: dict, body=None) -> str:
        for key in ("clientId", "client_id"):
            value = query.get(key)
            if value and value[0]:
                return value[0]
        if isinstance(body, dict) and isinstance(body.get("client_id"), str):
            return body["client_id"]
        return ""

    @staticmethod
    def _prompt_id(path: str, query: dict) -> str:
        match = re.match(r"^/history/([^/]+)", path)
        if match:
            return urllib.parse.unquote(match.group(1))
        for key in ("prompt_id", "promptId"):
            if query.get(key) and query[key][0]:
                return query[key][0]
        return ""

    def _file_index(self, path: str, query: dict) -> int | None:
        if path != "/view" or not query.get("filename"):
            return None
        name = query["filename"][0]
        subfolder = (query.get("subfolder") or [""])[0]
        kind = (query.get("type") or [""])[0]
        return self.files.get((kind, subfolder, name), self.names.get(name))

    def view_prompt_id(self, path: str, query: dict) -> str:
        if path != "/view" or not query.get("filename"):
            return ""
        name = query["filename"][0]
        with self.lock:
            if "subfolder" in query and "type" in query:
                subfolder = (query.get("subfolder") or [""])[0]
                kind = (query.get("type") or [""])[0]
                prompt_ids = self.file_prompts.get((kind, subfolder, name), set())
            else:
                prompt_ids = {pid
                              for (kind, subfolder, filename), pids in self.file_prompts.items()
                              if filename == name for pid in pids}
        return next(iter(prompt_ids)) if len(prompt_ids) == 1 else ""

    def choose(self, method: str, path: str, query: dict, request_json=None) -> int:
        client = self._client(query, request_json)
        prompt_id = self._prompt_id(path, query)
        file_idx = self._file_index(path, query)
        with self.lock:
            if prompt_id and prompt_id in self.prompts:
                return self.prompts[prompt_id]
            if file_idx is not None:
                return file_idx
            if client and client in self.clients:
                return self.clients[client]
            if method == "POST" and path == "/prompt":
                before = (self.rr, self.last, self.clients.get(client))
                candidates = set()
                if isinstance(request_json, dict):
                    raw = json.dumps(request_json.get("prompt") or {}, ensure_ascii=False)
                    candidates = {idx for name, idx in self.names.items() if name and name in raw}
                if client and client in self.clients:
                    idx = self.clients[client]
                elif len(candidates) == 1:
                    idx = next(iter(candidates))
                else:
                    idx = self._next()
                if client:
                    self.clients[client] = idx
                self.last = idx
                if before != (self.rr, self.last, self.clients.get(client)):
                    self._save_locked()
                return idx
            if len(self.clients) == 1:
                return next(iter(self.clients.values()))
            return self.last if self.last is not None else 0

    def choose_ws(self, client: str) -> int:
        with self.lock:
            if client in self.clients:
                return self.clients[client]
            idx = self._next()
            if client:
                self.clients[client] = idx
            self._save_locked()
            return idx

    def remember(self, method: str, path: str, query: dict, request_json, status: int, body: bytes) -> None:
        if status != 200 or not body:
            return
        try:
            data = json.loads(body)
        except (ValueError, UnicodeDecodeError):
            return
        with self.lock:
            changed = False
            client = self._client(query, request_json)
            if method == "POST" and path == "/prompt" and isinstance(data, dict):
                prompt_id = data.get("prompt_id")
                if isinstance(prompt_id, str):
                    idx = self.clients.get(client, self.last)
                    if idx is not None and self.prompts.get(prompt_id) != idx:
                        self.prompts[prompt_id] = idx
                        changed = True
            elif method == "POST" and path.startswith("/upload/") and isinstance(data, dict):
                name = data.get("name")
                if isinstance(name, str):
                    idx = self.clients.get(client, self.last if self.last is not None else 0)
                    changed = self._remember_file(
                        data.get("type") or "", data.get("subfolder") or "", name, idx)
            elif method == "GET" and path.startswith("/history") and isinstance(data, dict):
                idx = self.choose(method, path, query)
                prompt_id = self._prompt_id(path, query)
                if prompt_id and self.prompts.get(prompt_id) != idx:
                    self.prompts[prompt_id] = idx
                    changed = True
                for history_id, entry in data.items():
                    if isinstance(history_id, str) and isinstance(entry, dict):
                        if self.prompts.get(history_id) != idx:
                            self.prompts[history_id] = idx
                            changed = True
                        if self._learn_files(entry.get("outputs"), idx, history_id):
                            changed = True
            if changed:
                self._save_locked()

    def _remember_file(self, kind, subfolder, name, idx: int) -> bool:
        if not isinstance(kind, str) or not isinstance(subfolder, str) or not isinstance(name, str):
            return False
        changed = False
        key = (kind, subfolder, name)
        if self.files.get(key) != idx:
            self.files[key] = idx
            changed = True
        if self.names.get(name) != idx:
            self.names[name] = idx
            changed = True
        if "/" in name:
            short = name.rsplit("/", 1)[-1]
            if self.names.get(short) != idx:
                self.names[short] = idx
                changed = True
        return changed

    def remember_input(self, subfolder: str, name: str, idx: int) -> None:
        with self.lock:
            if self._remember_file("input", subfolder, name, idx):
                self._save_locked()

    def _learn_files(self, value, idx: int, prompt_id: str = "") -> bool:
        changed = False
        if isinstance(value, dict):
            name = value.get("filename")
            if isinstance(name, str):
                kind = value.get("type") or "output"
                subfolder = value.get("subfolder") or ""
                changed = self._remember_file(kind, subfolder, name, idx)
                if prompt_id and isinstance(kind, str) and isinstance(subfolder, str):
                    self.file_prompts.setdefault((kind, subfolder, name), set()).add(prompt_id)
            for child in value.values():
                if self._learn_files(child, idx, prompt_id):
                    changed = True
        elif isinstance(value, list):
            for child in value:
                if self._learn_files(child, idx, prompt_id):
                    changed = True
        return changed


class DesignHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address, router: Router, userdata: str, state_dir: str | None = None):
        self.router = router
        self.userdata = userdata
        self.queue_lock = threading.Lock()
        self.queue_epoch_lock = threading.Lock()
        self.queue_epoch = 0
        self.queue_cache: tuple[float, str, bytes, int] | None = None
        self.static_cache = StaticCache()
        super().__init__(address, Handler)
        self.stats_cache = SystemStatsCache(
            router.upstreams, userdata, self.server_address[1], state_dir)

    def note_prompt_accepted(self) -> None:
        with self.queue_epoch_lock:
            self.queue_epoch += 1


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server: DesignHTTPServer

    def log_message(self, fmt, *args):
        pass

    def _body(self) -> bytes:
        length = int(self.headers.get("Content-Length") or 0)
        return self.rfile.read(length) if length else b""

    def _headers(self) -> dict:
        return {k: v for k, v in self.headers.items()
                if k.lower() not in HOP_HEADERS and k.lower() != "sec-fetch-site"}

    def _cors(self) -> None:
        origin = self.headers.get("Origin")
        self.send_header("Access-Control-Allow-Origin", origin or "*")
        if origin:
            self.send_header("Vary", "Origin")
            self.send_header("Access-Control-Allow-Credentials", "true")
        if self.headers.get("Access-Control-Request-Private-Network"):
            self.send_header("Access-Control-Allow-Private-Network", "true")

    def _options(self) -> None:
        self.send_response(204)
        self._cors()
        self.send_header("Access-Control-Allow-Methods", "GET, HEAD, POST, PUT, DELETE, PATCH, OPTIONS")
        requested = self.headers.get("Access-Control-Request-Headers")
        self.send_header("Access-Control-Allow-Headers", requested or "*")
        self.send_header("Access-Control-Expose-Headers", "*")
        self.send_header("Access-Control-Max-Age", "600")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _upstream(self, idx: int):
        host, port = self.server.router.upstreams[idx]
        conn = http.client.HTTPConnection(host, port, timeout=300)
        return conn, (host, port)

    def _input_exists(self, idx: int, subfolder: str, name: str,
                      timeout: float | None = None) -> bool:
        query = urllib.parse.urlencode({"filename": name, "type": "input", "subfolder": subfolder})
        host, port = self.server.router.upstreams[idx]
        conn = http.client.HTTPConnection(host, port,
                                          timeout=MEDIA_STAGE_TIMEOUT if timeout is None else timeout)
        try:
            conn.request("HEAD", "/view?" + query)
            resp = conn.getresponse()
            resp.read()
            return resp.status == 200
        finally:
            conn.close()

    def _upload_input(self, idx: int, path: str, subfolder: str, name: str,
                      timeout: float | None = None) -> None:
        boundary = "LibTVH3" + hashlib.sha256(os.urandom(16)).hexdigest()[:16]
        host, port = self.server.router.upstreams[idx]
        file_size = os.path.getsize(path)
        head = (
            f"--{boundary}\r\n"
            'Content-Disposition: form-data; name="type"\r\n\r\ninput\r\n'
            f"--{boundary}\r\n"
            'Content-Disposition: form-data; name="overwrite"\r\n\r\ntrue\r\n'
            f"--{boundary}\r\n"
            'Content-Disposition: form-data; name="subfolder"\r\n\r\n'
            f"{subfolder}\r\n"
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="image"; filename="{name}"\r\n'
            "Content-Type: application/octet-stream\r\n\r\n"
        ).encode("utf-8")
        tail = f"\r\n--{boundary}--\r\n".encode("ascii")
        conn = http.client.HTTPConnection(host, port,
                                          timeout=MEDIA_STAGE_TIMEOUT if timeout is None else timeout)
        try:
            conn.putrequest("POST", "/upload/image")
            conn.putheader("Content-Type", f"multipart/form-data; boundary={boundary}")
            conn.putheader("Content-Length", str(len(head) + file_size + len(tail)))
            conn.endheaders()
            conn.send(head)
            with open(path, "rb") as fh:
                while True:
                    chunk = fh.read(1024 * 1024)
                    if not chunk:
                        break
                    conn.send(chunk)
            conn.send(tail)
            resp = conn.getresponse()
            data = resp.read()
            if resp.status != 200:
                raise OSError(f"参考素材上传 {host}:{port} 失败：HTTP {resp.status} "
                              + data[:300].decode("utf-8", "replace"))
            try:
                result = json.loads(data.decode("utf-8"))
            except (ValueError, UnicodeDecodeError):
                result = {}
            if result.get("name") != name or result.get("subfolder", "") != subfolder:
                raise OSError(f"参考素材上传后的名称不一致：{result!r}，原路径 {subfolder}/{name}")
        finally:
            conn.close()

    def _emit_media_stage(self, idx: int, uploaded, existing, refs, started: float,
                          error: str | None = None, request_json=None) -> None:
        host, port = self.server.router.upstreams[idx]
        data = {"upstream": f"{host}:{port}", "uploaded": uploaded, "existing": existing,
                "ms": int(round((time.monotonic() - started) * 1000)), "refs": refs,
                # 观察层要把这段暂存钉回那次提交：此刻还没转发，拿不到 prompt_id，只能带
                # 与 /prompt 同源的 sig（+ client_id）做连接键
                "sig": shim.workflow_signature(request_json or {}),
                "client_id": str((request_json or {}).get("client_id") or "")}
        if error is None:
            ev("prompt.media", data)
        else:
            data["error"] = error
            ev("prompt.media.failed", data, "warn")

    def _stage_prompt_media(self, idx: int, request_json) -> None:
        started = time.monotonic()
        # 整段暂存共享 MEDIA_STAGE_TIMEOUT：HEAD 与每次上传只拿「剩余预算」。每步各算一份的话，
        # 两张图就能叠到 90 s+，又把 gateway 的 60 s 结论甩在前面了。
        deadline = started + MEDIA_STAGE_TIMEOUT
        uploaded: list[str] = []
        existing: list[str] = []
        refs: list[dict] = []
        for ref in prompt_media_refs(request_json):
            path = local_media_path(self.server.userdata, ref)
            if not path:
                continue
            subfolder, _, name = ref.rpartition("/")
            item: dict = {"ref": ref, "bytes": os.path.getsize(path)}
            refs.append(item)
            mark = time.monotonic()
            try:
                left = deadline - time.monotonic()
                if left <= 0:
                    raise TimeoutError(f"media stage budget {MEDIA_STAGE_TIMEOUT}s exceeded")
                exists = self._input_exists(idx, subfolder, name, timeout=max(0.05, left))
                item["head_ms"] = int(round((time.monotonic() - mark) * 1000))
                if exists:
                    existing.append(ref)
                    item["action"] = "existing"
                else:
                    left = deadline - time.monotonic()
                    if left <= 0:
                        raise TimeoutError(f"media stage budget {MEDIA_STAGE_TIMEOUT}s exceeded")
                    mark = time.monotonic()
                    self._upload_input(idx, path, subfolder, name, timeout=max(0.05, left))
                    item["upload_ms"] = int(round((time.monotonic() - mark) * 1000))
                    uploaded.append(ref)
                    item["action"] = "uploaded"
            except (OSError, http.client.HTTPException) as exc:
                item["err"] = f"{type(exc).__name__}: {exc}"
                self._emit_media_stage(idx, uploaded, existing, refs, started,
                                       error=item["err"], request_json=request_json)
                raise
            self.server.router.remember_input(subfolder, name, idx)
        if uploaded or existing:
            self._emit_media_stage(idx, uploaded, existing, refs, started,
                                   request_json=request_json)

    def _send_response(self, resp, data: bytes | None) -> None:
        self.send_response(resp.status, resp.reason)
        for key, value in resp.getheaders():
            lower = key.lower()
            if lower in HOP_HEADERS or lower in CORS_HEADERS:
                continue
            self.send_header(key, value)
        self._cors()
        length = resp.getheader("Content-Length")
        chunked = False
        if data is not None:
            length = str(len(data))
        if length is not None:
            self.send_header("Content-Length", length)
        elif self.command != "HEAD" and resp.status not in (204, 304):
            self.send_header("Transfer-Encoding", "chunked")
            chunked = True
        self.end_headers()
        self._response_started = True
        if self.command == "HEAD" or resp.status in (204, 304):
            return
        if data is not None:
            self.wfile.write(data)
            return
        while True:
            block = resp.read(65536)
            if not block:
                break
            if chunked:
                self.wfile.write(f"{len(block):X}\r\n".encode("ascii") + block + b"\r\n")
            else:
                self.wfile.write(block)
        if not chunked and resp.length:
            raise http.client.IncompleteRead(b"", resp.length)
        if chunked:
            self.wfile.write(b"0\r\n\r\n")

    def _send_cached(self, headers: list, body: bytes) -> None:
        """回放缓存里的静态件：只重发当时存的响应头，Content-Length 按实际字节重算。"""
        self.send_response(200, "OK")
        for key, value in headers:
            lower = key.lower()
            if lower in HOP_HEADERS or lower in CORS_HEADERS or lower == "content-length":
                continue
            self.send_header(key, value)
        self._cors()
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self._response_started = True
        if self.command != "HEAD":
            self.wfile.write(body)

    def _handle_system_stats(self, path: str) -> None:
        cache = self.server.stats_cache
        snap = cache.ensure()
        if snap is None:
            ev("upstream.error", {"path": path, "err": "all system_stats upstreams failed"}, "error")
            self.send_error(502, "system_stats upstream unavailable")
            return
        body, upstream, state, refresh = snap
        try:
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self._cors()
            self.end_headers()
            self.wfile.write(body)
            ev("http.request", {"method": "GET", "path": path, "status": 200,
                                "upstream": upstream, "statsCache": state})
        finally:
            # 客户端提前断开也不能把 refreshing 永久留在 True。
            if refresh:
                threading.Thread(target=cache.refresh, daemon=True).start()

    def _queue_one(self, idx: int) -> tuple[dict | None, str]:
        host, port = self.server.router.upstreams[idx]
        name = f"{host}:{port}"
        conn = http.client.HTTPConnection(host, port, timeout=QUEUE_FETCH_TIMEOUT)
        try:
            headers = self._headers()
            headers["Accept-Encoding"] = "identity"
            conn.request("GET", self.path, headers=headers)
            resp = conn.getresponse()
            raw = resp.read()
            if resp.status != 200:
                return None, f"{name}: HTTP {resp.status}"
            data = json.loads(raw.decode("utf-8"))
            if (not isinstance(data, dict)
                    or not isinstance(data.get("queue_running"), list)
                    or not isinstance(data.get("queue_pending"), list)):
                return None, f"{name}: invalid queue response"
            return data, ""
        except (OSError, http.client.HTTPException, ValueError) as exc:
            return None, f"{name}: {type(exc).__name__}: {exc}"
        finally:
            conn.close()

    def _handle_queue(self, path: str) -> None:
        # gateway 用 /queue 判断 prompt 是否还活着；只返回某一台会把其他卡上的任务误判为丢失。
        # 锁同时承担单飞：并发查询等待同一份结果，TTL 内不再重复打三台。
        with self.server.queue_lock:
            with self.server.queue_epoch_lock:
                epoch = self.server.queue_epoch
            cached = self.server.queue_cache
            if (cached and cached[1] == self.path and cached[3] == epoch
                    and time.monotonic() - cached[0] <= QUEUE_CACHE_TTL):
                body = cached[2]
                cached_queue = True
            else:
                results: list[tuple[dict | None, str] | None] = [None] * len(self.server.router.upstreams)

                def fetch(idx: int) -> None:
                    results[idx] = self._queue_one(idx)

                threads = [threading.Thread(target=fetch, args=(idx,), daemon=True)
                           for idx in range(len(results))]
                for thread in threads:
                    thread.start()
                for thread in threads:
                    thread.join()
                queues = []
                errors = []
                for result in results:
                    data, error = result or (None, "missing result")
                    if data is not None:
                        queues.append(data)
                    if error:
                        errors.append(error)
                if errors or len(queues) != len(results):
                    detail = "; ".join(errors) or "queue fanout incomplete"
                    ev("upstream.error", {"path": path, "err": detail}, "error")
                    self.send_error(502, "queue upstream unavailable")
                    return
                merged: dict = {}
                for data in queues:
                    for key, value in data.items():
                        if key in ("queue_running", "queue_pending"):
                            merged.setdefault(key, []).extend(value)
                        elif key not in merged:
                            merged[key] = value
                body = json.dumps(merged, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
                with self.server.queue_epoch_lock:
                    if epoch == self.server.queue_epoch:
                        self.server.queue_cache = (time.monotonic(), self.path, body, epoch)
                cached_queue = False
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self._cors()
        self.end_headers()
        self.wfile.write(body)
        ev("http.request", {
            "method": "GET", "path": path, "status": 200,
            "upstream": "all", "upstreams": [f"{h}:{p}" for h, p in self.server.router.upstreams],
            "queueCache": "hit" if cached_queue else "miss",
            "queueRunning": len(merged.get("queue_running", [])) if not cached_queue else None,
        })

    def _send_error_json(self, status: int, err_type: str, message: str) -> None:
        """代理自己判定的失败必须回 JSON：send_error 的 HTML 错误页到 Design 侧就成了
        「Unexpected token '<' … is not valid JSON」，把已经确定的失败降级成
        PROVIDER_OUTCOME_UNKNOWN，真实原因（素材暂存超时等）就查不出来了。
        形状跟 ComfyUI 自己的校验错误一致，前端与 gateway 都按这个解析。"""
        body = json.dumps({"error": {"type": err_type, "status_code": status,
                                     "message": message},
                           "node_errors": {}}, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self._cors()
        self.end_headers()
        self.wfile.write(body)

    def _note_prompt_submission(self, request_json, resp, data, upstream) -> tuple[str, str] | None:
        if not data or not self.server.router.state_dir:
            return None
        try:
            resp_json = json.loads(data.decode("utf-8", "ignore"))
        except ValueError:
            resp_json = None
        upstream_name = f"{upstream[0]}:{upstream[1]}"
        seen = observe_prompt(self.server.router.state_dir, resp.status, request_json,
                              resp_json, upstream_name)
        if seen:
            # 浏览器那条 WS 随时会断 → 自己再挂一条只读探针，③ 才不会变成「只有轮询」
            threading.Thread(target=probe_generation,
                             args=(upstream, self.server.router.state_dir, seen[0]),
                             daemon=True).start()
        return seen

    def _handle(self) -> None:
        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path
        route_path = "/" if path == "/api" else path[4:] if path.startswith("/api/") else path
        query = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)
        body = self._body()
        if self.command == "OPTIONS":
            self._options()
            return
        request_json = None
        content_type = (self.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
        if content_type == "application/json" and body:
            try:
                request_json = json.loads(body)
            except ValueError:
                request_json = None
        if self.command == "GET" and route_path == "/system_stats":
            self._handle_system_stats(path)
            return
        if self.command == "GET" and route_path == "/queue" and len(self.server.router.upstreams) > 1:
            self._handle_queue(path)
            return
        idx = self.server.router.choose(self.command, route_path, query, request_json)
        cache = self.server.static_cache
        # 键用完整 path（不是 route_path）：`/extensions/x` 与 `/api/extensions/x` 上游是两条路，
        # 不能因为剥前缀就共用一个缓存槽。
        cache_key = ((idx, path) if StaticCache.cacheable(self.command, route_path) else None)
        if cache_key is not None:
            hit = cache.get(cache_key)
            if hit is not None:
                cache.maybe_emit()
                try:
                    self._send_cached(*hit)
                except (BrokenPipeError, ConnectionResetError):
                    self.close_connection = True
                    return
                ev("http.request", {"method": self.command, "path": path or "/", "status": 200,
                                    "upstream": f"{self.server.router.upstreams[idx][0]}:"
                                                f"{self.server.router.upstreams[idx][1]}",
                                    "cache": "hit"})
                return
        buffer_response = (
            (self.command == "POST" and route_path in ("/prompt", "/upload/image"))
            or (self.command == "GET" and route_path.startswith("/history"))
        )
        conn = None
        try:
            if self.command == "POST" and route_path == "/prompt":
                self._stage_prompt_media(idx, request_json)
            conn, upstream = self._upstream(idx)
            headers = self._headers()
            if cache_key is not None:
                # 只收 identity 才谈得上「同一份字节」，否则把压缩流回放给没要 gzip 的客户端是错的
                headers = {k: v for k, v in headers.items() if k.lower() != "accept-encoding"}
            conn.request(self.command, self.path, body=body or None, headers=headers)
            resp = conn.getresponse()
            cache_size = cache.body_size(resp) if cache_key is not None else None
            data = resp.read() if (buffer_response or cache_size is not None) else None
            if (cache_key is not None and data is not None and cache_size is not None
                    and len(data) == cache_size):
                cache.put(cache_key, [(k, v) for k, v in resp.getheaders()
                                      if k.lower() not in HOP_HEADERS
                                      and k.lower() not in CORS_HEADERS
                                      and k.lower() != "content-length"], data)
                cache.maybe_emit()
            if self.command == "POST" and route_path == "/prompt" and resp.status == 200:
                self.server.note_prompt_accepted()
            if data is not None:
                self.server.router.remember(self.command, route_path, query, request_json, resp.status, data)
            try:
                self._send_response(resp, data)
            except (BrokenPipeError, ConnectionResetError) as exc:
                # 客户端提前取消：新版前端的 <img>/<video> 预览被重渲染打断（/api/view 这类
                # MiB 级响应最容易撞上）。上游那条连接是好的 —— 每次请求都用新建的
                # HTTPConnection，小请求头不可能 EPIPE，读上游只会 EOF/RemoteDisconnected。
                # 混进 upstream.error 会把一次成功的生成染成 ERR，所以分开记。
                seen = (self._note_prompt_submission(request_json, resp, data, upstream)
                        if route_path == "/prompt" else None)
                disconnected = {"path": path, "err": str(exc),
                                "upstream": f"{upstream[0]}:{upstream[1]}",
                                "status": resp.status}
                if seen:
                    disconnected["prompt_id"], disconnected["sig"] = seen
                ev("client.disconnected", disconnected, "info")
                self.close_connection = True
                return
            event = {"method": self.command, "path": path or "/",
                     "status": resp.status, "upstream": f"{upstream[0]}:{upstream[1]}"}
            if cache_key is not None:
                event["cache"] = "miss"
            if self.command == "GET" and route_path == "/view":
                prompt_id = self.server.router.view_prompt_id(route_path, query)
                if prompt_id:
                    event["prompt_id"] = prompt_id
            if self.command == "POST" and route_path == "/prompt":
                seen = self._note_prompt_submission(request_json, resp, data, upstream)
                if seen:
                    # 会话锚点：观察层按 prompt_id 把 ③ 的帧归到这次，按 sig 找同类台账
                    event["prompt_id"], event["sig"] = seen
            if resp.status >= 400:
                event.update({
                    "origin": self.headers.get("Origin", ""),
                    "referer": self.headers.get("Referer", ""),
                    "userAgent": self.headers.get("User-Agent", ""),
                    "secFetchSite": self.headers.get("Sec-Fetch-Site", ""),
                })
                if data:
                    event["responseBody"] = data[:500].decode("utf-8", "replace")
            ev("http.request", event, "warn" if resp.status >= 400 else "info")
        except (OSError, http.client.HTTPException) as exc:
            timed_out = isinstance(exc, (TimeoutError, socket.timeout))
            ev("upstream.error", {"path": path, "err": str(exc)}, "error")
            if not getattr(self, "_response_started", False) and not self.wfile.closed:
                try:
                    self._send_error_json(
                        504 if timed_out else 502,
                        "proxy_upstream_timeout" if timed_out else "proxy_upstream_unavailable",
                        f"{self.command} {path or '/'}: {exc}")
                except OSError:
                    pass
            self.close_connection = True
        finally:
            if conn is not None:
                conn.close()

    do_GET = do_POST = do_PUT = do_DELETE = do_PATCH = do_HEAD = do_OPTIONS = _handle

    def handle_one_request(self):
        self._response_started = False
        try:
            self.raw_requestline = self.rfile.readline(65537)
            if not self.raw_requestline:
                self.close_connection = True
                return
            if not self.parse_request():
                return
            if (self.headers.get("Upgrade") or "").lower() == "websocket":
                self._ws_tunnel()
                self.close_connection = True
                return
            method = getattr(self, "do_" + self.command, None)
            if method is None:
                self.send_error(501)
            else:
                method()
            self.wfile.flush()
        except TimeoutError:
            self.close_connection = True

    def _ws_tunnel(self) -> None:
        parsed = urllib.parse.urlsplit(self.path)
        query = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)
        client = Router._client(query)
        idx = self.server.router.choose_ws(client)
        host, port = self.server.router.upstreams[idx]
        try:
            upstream = socket.create_connection((host, port), timeout=15)
        except OSError as exc:
            ev("ws.connect_failed", {"err": str(exc)}, "error")
            self.send_error(502)
            return
        upstream.settimeout(None)
        lines = [f"{self.command} {self.path} HTTP/1.1", f"Host: {host}:{port}"]
        for key, value in self.headers.items():
            lower = key.lower()
            if lower in ("host", "content-length", "accept-encoding", "sec-fetch-site"):
                continue
            if lower == "connection":
                value = "Upgrade"
            lines.append(f"{key}: {value}")
        upstream.sendall(("\r\n".join(lines) + "\r\n\r\n").encode("iso-8859-1"))
        buf = b""
        while b"\r\n\r\n" not in buf:
            block = upstream.recv(4096)
            if not block:
                self.send_error(502)
                upstream.close()
                return
            buf += block
        head, rest = buf.split(b"\r\n\r\n", 1)
        self.wfile.write(head + b"\r\n\r\n")
        self.wfile.flush()
        ledger = self.server.router.state_dir
        seen = ws_seen(ledger)
        # 没有数据目录（测试里的裸 Router）→ 干脆不旁路：没有台账就没有归属，
        # 不归属的帧会把别人 job 的进度算到我们这次头上
        note = (lambda chunk: ws_note(ledger, seen, chunk)) if ledger else None
        if rest:
            self.connection.sendall(rest)
            note(rest)
        ev("ws.open", {"client": client, "upstream": f"{host}:{port}"})

        def pump(src, dst, tap=None):
            try:
                while True:
                    block = src.recv(65536)
                    if not block:
                        break
                    dst.sendall(block)              # 转写的字节一个不改
                    if tap is not None:
                        tap(block)                  # 发完再顺路读帧
            except OSError:
                pass
            finally:
                try:
                    dst.shutdown(socket.SHUT_WR)
                except OSError:
                    pass

        first = threading.Thread(target=pump, args=(self.connection, upstream), daemon=True)
        # 只有上游 → 浏览器这一路推进度帧（浏览器 → 上游那条不许旁路读，方向不对）
        second = threading.Thread(target=pump, args=(upstream, self.connection, note), daemon=True)
        first.start()
        second.start()
        first.join()
        second.join()
        upstream.close()
        ev("ws.closed", {"client": client, "upstream": f"{host}:{port}"})


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("command", nargs="?", default="serve",
                    choices=("serve", "prepare-state", "restore-state", "purge-state"))
    ap.add_argument("--data-dir", default=os.environ.get("HUB_PLUGIN_DATA_DIR") or DEFAULT_DATA_DIR)
    ap.add_argument("--install-dir", default="")
    ap.add_argument("--plugin-dir", default=DEFAULT_PLUGIN_DIR)
    ap.add_argument("--bundle-target", default="")
    ap.add_argument("--port", type=int, default=DEFAULT_PORT)
    ap.add_argument("--upstream", action="append", default=[],
                    help="host:port，可重复；默认按内外网档案的三台 4090")
    args = ap.parse_args()
    target = args.bundle_target or default_target()

    if args.command == "restore-state":
        print(json.dumps({"result": restore_backend_state(args.data_dir)}, ensure_ascii=False))
        return 0
    if args.command == "purge-state":
        result = restore_backend_state(args.data_dir)
        print(json.dumps({"restore": result,
                          "purge": purge_prepared_state(args.data_dir, args.install_dir)},
                         ensure_ascii=False, indent=2))
        return 0

    info = prepare_state(args.data_dir, args.install_dir, args.plugin_dir, target)
    if args.command == "prepare-state":
        print(json.dumps(info, ensure_ascii=False, indent=2))
        return 0

    os.makedirs(args.data_dir, exist_ok=True)
    global LOG_PATH, ev
    LOG_PATH = os.path.join(args.data_dir, "design-proxy.jsonl")
    ev = shim.make_emitter(LOG_PATH, "design", "local.design.proxy")
    if args.upstream:
        upstreams = [parse_addr(value) for value in args.upstream]
    else:
        upstreams = shim.upstream_cluster()
    router = Router(upstreams, args.data_dir)
    try:
        server = DesignHTTPServer(("127.0.0.1", args.port), router, info["userdata"], args.data_dir)
    except OSError as exc:
        # 绑不上端口必须落一条 error 事件：LaunchAgent 的 KeepAlive 会每 15 s 重试，
        # 只往 stderr 打的话事件流一片空白，看起来像「服务还活着」。客户端升级后
        # 真有可能是它自己装的托管后端抢走了 18188。
        ev("bind_failed", {"port": args.port, "error": str(exc),
                           "hint": "谁在听 18188：lsof -nP -iTCP:%d -sTCP:LISTEN" % args.port}, "error")
        print(f"❌ 127.0.0.1:{args.port} 绑不上（已被占用）：{exc}", file=sys.stderr)
        return 1
    write_backend_state(info, os.getpid(), args.port)
    ev("start", {"pid": os.getpid(), "port": args.port,
                 "upstreams": [f"{h}:{p}" for h, p in upstreams],
                 "installDir": info["installDir"], "userdata": info["userdata"]})
    print(f"MiniMax Design 伪装后端：http://127.0.0.1:{args.port} -> "
          + ", ".join(f"{h}:{p}" for h, p in upstreams), flush=True)

    def stop(signum, frame):
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, stop)
    try:
        server.serve_forever(poll_interval=0.5)
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        result = restore_backend_state(args.data_dir)
        ev("stop", {"pid": os.getpid(), "state": result})
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except DesignError as exc:
        print(f"❌ {exc}", file=sys.stderr)
        sys.exit(1)
    except OSError as exc:
        print(f"❌ {exc}", file=sys.stderr)
        sys.exit(1)
