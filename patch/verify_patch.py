#!/usr/bin/env python3
"""补丁漂移防线：LibTV 自动更新后，判定 11 处门禁补丁是否仍然可用。

锚点全部复用 patch_asar.PATCH_VARIANTS，避免两处定义漂移。
混合版本过渡期按实际形态选择 1.1.21 / 1.1.22 锚点集。

逐锚点状态：
  PATCHED     补丁已在目标里（new 恰好 1 次）
  PATCHABLE   未打补丁但锚点健在（old 恰好 1 次）→ 可重放 patch_asar.py
  AMBIGUOUS   锚点出现 >1 次 → patch_asar 的 count==1 断言会 abort
  DRIFT       锚点和新形态都找不到 → 上游改了代码，补丁必须重写（LibTV-DESIGN.md §6）
  MISSING-FILE 补丁所在 chunk 文件不在（内容哈希改名 = 最常见的升级信号）

跑法：
  python3 patch/verify_patch.py                # 自动扫描解包目录 + 各 app.asar 候选
  python3 patch/verify_patch.py --record       # 把当前已知good 状态写进 patch/patch-baseline.json
  python3 patch/verify_patch.py --diff         # 与基线比较，列出变化
  python3 patch/verify_patch.py --apply        # 全部 PATCHABLE 时对解包目录重放补丁
退出码：0 = 无漂移；1 = 有漂移；2 = 用法/目标缺失
"""
from __future__ import annotations

import argparse
import glob
import hashlib
import json
import os
import plistlib
import re
import subprocess
import sys

from patch_asar import BASE, DEFAULT_PATCH_SET, PATCH_VARIANTS

HERE = os.path.dirname(os.path.abspath(__file__))          # <root>/patch
ROOT = os.path.dirname(HERE)                               # <root>
BASELINE = os.path.join(HERE, "patch-baseline.json")
PATCH_ASAR = os.path.join(HERE, "patch_asar.py")
LOCAL_SHIM = os.path.join(ROOT, "runtime", "shim.py")
UNPACKED_MAIN = os.path.join(ROOT, "vendor", "app.asar.orig.unpacked", "main")

# 按重要性排序：先实际跑着的打过补丁的 bundle，再本仓库产物，再厂商原始安装
# /tmp 里的补丁副本名字会变（P → M/N/O…），也可能多个并存 → 动态发现，别硬编码
ASAR_CANDIDATES = [
    os.path.join(d, "Contents/Resources/app.asar")
    for d in sorted({os.path.realpath(p)
                     for p in glob.glob("/tmp/LibTV-*.app") + glob.glob("/private/tmp/LibTV-*.app")},
                    key=lambda p: os.path.getmtime(os.path.join(p, "Contents/Resources/app.asar"))
                    if os.path.isfile(os.path.join(p, "Contents/Resources/app.asar")) else 0,
                    reverse=True)
] + [
    os.path.join(ROOT, "build", "app.asar.patched"),
    "/Applications/LibTV.app/Contents/Resources/app.asar",
]

RUNTIME_PY = os.path.expanduser(
    "~/Library/Application Support/LibTV/local-h3/runtime/*/python_embeded/python.exe")

# 这两个 chunk 带内容哈希名，LibTV 一升级就会改名 → 单独的漂移信号
NAME_PATTERNS = {
    "consent": "model-license-consent-store-*.js",
    "local-h3": "local-h3-startup-dependencies-*.js",
}

STATUS_MARK = {"PATCHED": "✅", "PATCHABLE": "🟡", "OK": "✅", "DRIFT": "❌",
               "AMBIGUOUS": "❌", "MISSING-FILE": "❌", "NOT-DEPLOYED": "⚪"}


def classify(n_old: int, n_new: int) -> str:
    if n_new == 1 and n_old == 0:
        return "PATCHED"
    if n_old == 1:
        return "PATCHABLE"
    if n_old > 1:
        return "AMBIGUOUS"
    return "DRIFT"


def sha256_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for blk in iter(lambda: fh.read(1 << 20), b""):
            h.update(blk)
    return h.hexdigest()


def app_version_for(target: str) -> str | None:
    """从 asar 往上找 bundle 的 Info.plist 读版本号。"""
    bundle = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(target))))
    plist = os.path.join(bundle, "Contents", "Info.plist")
    if not os.path.isfile(plist):
        return None
    try:
        with open(plist, "rb") as fh:
            info = plistlib.load(fh)
        return f"{info.get('CFBundleShortVersionString')}-{info.get('CFBundleVersion')}"
    except Exception:
        return None


def _variant_score(rows: list[dict]) -> int:
    weights = {"PATCHED": 4, "PATCHABLE": 3, "AMBIGUOUS": 2}
    return sum(weights.get(r["status"], 0) for r in rows if r["scope"] != "filename")


def _best_variant(candidates: list[tuple[str, list[dict]]]) -> list[dict]:
    # PATCH_VARIANTS 的声明顺序决定全 DRIFT 时的默认版本（当前为新版）。
    return max(candidates, key=lambda item: _variant_score(item[1]))[1]


def patch_set_of(rows: list[dict]) -> str:
    return next((r.get("patch_set") for r in rows if r.get("patch_set")), DEFAULT_PATCH_SET)


def check_asar(asar: str) -> list[dict]:
    """按字节在 asar 里数锚点（asar 默认不压缩文件内容）。"""
    with open(asar, "rb") as fh:
        blob = fh.read()
    candidates = []
    for version, spec in PATCH_VARIANTS.items():
        rows = []
        # chunk 改名是升级最常见的信号：先判文件名形态，避免旧版锚点集在新 asar 上假 PATCHED
        name_bad = False
        for key, pat in NAME_PATTERNS.items():
            hard = os.path.basename(spec[key]).encode()
            if blob.count(hard) == 0:
                hits = sorted({m.group(1).decode() for m in re.finditer(pat.replace('*', '([A-Za-z0-9_-]+)\\.js').encode(), blob)})
                rows.append({"scope": "filename", "label": f"{key} chunk 名匹配 patch_asar",
                             "status": "DRIFT", "old": 0, "new": 0, "found": hits,
                             "patch_set": version})
                name_bad = True
        if name_bad:
            candidates.append((version, rows))
            continue
        for path, label, old, new in spec["patches"]:
            n_old, n_new = blob.count(old.encode()), blob.count(new.encode())
            rows.append({"scope": os.path.basename(path), "label": label,
                         "status": classify(n_old, n_new), "old": n_old, "new": n_new,
                         "patch_set": version})
        candidates.append((version, rows))
    return _best_variant(candidates)


def check_dir(main_dir: str) -> list[dict]:
    candidates = []
    for version, spec in PATCH_VARIANTS.items():
        texts: dict[str, str | None] = {}
        rows: list[dict] = []
        for path, label, old, new in spec["patches"]:
            if path not in texts:
                p = os.path.join(main_dir, os.path.basename(path))
                texts[path] = open(p, encoding="utf-8").read() if os.path.isfile(p) else None
            txt = texts[path]
            if txt is None:
                rows.append({"scope": os.path.basename(path), "label": label,
                             "status": "MISSING-FILE", "old": 0, "new": 0,
                             "patch_set": version})
                continue
            n_old, n_new = txt.count(old), txt.count(new)
            rows.append({"scope": os.path.basename(path), "label": label,
                         "status": classify(n_old, n_new), "old": n_old, "new": n_new,
                         "patch_set": version})

        for key, pat in NAME_PATTERNS.items():
            hits = sorted(os.path.basename(p) for p in glob.glob(os.path.join(main_dir, pat)))
            hard = os.path.basename(spec[key])
            if not hits:
                rows.append({"scope": "filename", "label": f"{key} chunk 存在性",
                             "status": "MISSING-FILE", "old": 0, "new": 0, "found": [],
                             "patch_set": version})
            elif hard not in hits:
                rows.append({"scope": "filename", "label": f"{key} chunk 名匹配 patch_asar",
                             "status": "DRIFT", "old": 0, "new": 0, "found": hits,
                             "patch_set": version})
            else:
                rows.append({"scope": "filename", "label": f"{key} chunk 名匹配",
                             "status": "OK", "old": len(hits), "new": 0,
                             "patch_set": version})
        candidates.append((version, rows))
    return _best_variant(candidates)


def check_runtime() -> dict:
    """受管 python.exe（=shim 部署体）与工作区 shim.py 是否一致。"""
    dep = sorted(glob.glob(RUNTIME_PY))
    if not dep:
        return {"scope": "runtime", "label": "受管 python.exe（shim 部署体）",
                "status": "NOT-DEPLOYED", "old": 0, "new": 0}
    label = "受管 python.exe == 工作区 shim.py"
    rows = []
    local = open(LOCAL_SHIM, "rb").read()
    for path in dep:
        with open(path, "rb") as fh:
            blob = fh.read()
        body = blob.split(b"\n", 1)[1] if blob.startswith(b"#!") else blob
        same = hashlib.sha256(body).hexdigest() == hashlib.sha256(local).hexdigest()
        rows.append({"scope": "runtime", "label": f"{label}  [{os.path.basename(os.path.dirname(os.path.dirname(path)))}]",
                     "status": "OK" if same else "DRIFT", "old": 0, "new": 0})
    return rows[0] if len(rows) == 1 else rows


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--asar", action="append", default=[],
                    help="额外指定要检查的 app.asar（可重复）")
    ap.add_argument("--dir", action="append", default=[],
                    help="额外指定解包后的 main/ 目录（可重复）")
    ap.add_argument("--only", choices=["dir", "asar"], help="只检查某一类目标")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--record", action="store_true", help="写基线到 patch-baseline.json")
    ap.add_argument("--diff", action="store_true", help="与 patch-baseline.json 比较")
    ap.add_argument("--apply", action="store_true",
                    help=f"目标解包目录（{BASE}）全部 PATCHABLE 时重放 patch_asar.py")
    args = ap.parse_args()

    dirs = list(args.dir)
    if not dirs and args.only != "asar":
        auto = BASE if os.path.isdir(BASE) else UNPACKED_MAIN
        if os.path.isdir(auto):
            dirs = [auto]
    asars = list(args.asar)
    if not asars and args.only != "dir":
        asars = [p for p in ASAR_CANDIDATES if os.path.isfile(p)]
    if args.only == "asar":
        asars = asars or [p for p in ASAR_CANDIDATES if os.path.isfile(p)]

    if not dirs and not asars:
        print("没有可检查的目标：解包目录和 app.asar 都不存在", file=sys.stderr)
        print("先解包：npx asar extract <app.asar> /tmp/libtv_asar", file=sys.stderr)
        return 2

    targets, drift = {}, 0
    for d in dirs:
        targets[d] = check_dir(d)
    for a in asars:
        targets[a] = check_asar(a)
    rt = check_runtime()
    for rows in targets.values():
        rows.extend(rt if isinstance(rt, list) else [rt])

    for target, rows in targets.items():
        # runtime 行是「部署态」信号（受管 shim ≠ 工作区 shim），不是补丁锚点漂移：
        # 它由 ctl build 末尾的 deploy_shim 消除。把它算进漂移会让文档规定的
        # 「改 runtime/shim.py → ctl build」死锁（build 永远进不到部署那一步）。
        bad = [r for r in rows if r["scope"] != "runtime"
               and r["status"] not in ("PATCHED", "PATCHABLE", "OK")]
        pending = [r for r in rows if r["scope"] == "runtime" and r["status"] != "OK"]
        drift += len(bad)
        if not args.json:
            print(f"\n目标：{target}   版本：{app_version_for(target) or '未知'}"
                  f"   锚点集：{patch_set_of(rows)}")
            for r in rows:
                extra = f"  found={r['found']}" if r.get("found") else ""
                print(f"{STATUS_MARK[r['status']]} {r['label']:48s} {r['status']:12s}"
                      f" old={r['old']} new={r['new']}{extra}")
            print(("无漂移。" if not bad else f"❌ {len(bad)} 处漂移：补丁需重写（LibTV-DESIGN.md §6）。")
                  + ("  全部锚点未打补丁 → 可重放 patch_asar.py。"
                     if all(r["status"] == "PATCHABLE" for r in rows if r["scope"] != "runtime") else "")
                  + ("\n   ↳ 受管 shim ≠ 工作区 shim：待部署（ctl build 打包后会部署并 pkill 重载），"
                     "不阻断本次构建" if pending else ""))

    snap = {"app_version": next((app_version_for(t) for t in asars if app_version_for(t)), None),
            "targets": {t: {"sha256": sha256_file(t) if os.path.isfile(t) else None,
                            "patch_set": patch_set_of(rows),
                            "anchors": {r["label"]: r["status"] for r in rows}}
                        for t, rows in targets.items()}}

    if args.record:
        json.dump(snap, open(BASELINE, "w"), indent=2, ensure_ascii=False)
        print(f"\n已记录基线 → {BASELINE}")
    if args.diff:
        if not os.path.isfile(BASELINE):
            print("没有基线可比较，先 --record", file=sys.stderr)
            return 2
        base = json.load(open(BASELINE))
        print(f"\n基线 app_version={base.get('app_version')} → 当前 {snap['app_version']}")
        for t, rows in targets.items():
            bt = base.get("targets", {}).get(t)
            if bt is None:
                print(f"  新目标：{t}")
                continue
            for k, v in {r["label"]: r["status"] for r in rows}.items():
                if bt["anchors"].get(k) != v:
                    print(f"  变化 {os.path.basename(t)} :: {k}: {bt['anchors'].get(k)} → {v}")
            cur = snap["targets"][t]["sha256"]
            if cur and bt.get("sha256") and cur != bt["sha256"]:
                print(f"  asar 内容已变（{os.path.basename(t)}）→ 补丁产物需重建")

    if args.json:
        print(json.dumps(snap, indent=2, ensure_ascii=False))

    if args.apply:
        if BASE not in targets:
            print(f"--apply 只支持 {BASE}（patch_asar.py 里写死）", file=sys.stderr)
            return 2
        if any(r["status"] != "PATCHABLE" for r in targets[BASE] if r["scope"] != "runtime"):
            print("--apply 中止：目标不处于「全部锚点未打补丁」状态", file=sys.stderr)
            return 1
        subprocess.run([sys.executable, PATCH_ASAR, "--set", patch_set_of(targets[BASE])], check=True)

    return 1 if drift else 0


if __name__ == "__main__":
    sys.exit(main())
