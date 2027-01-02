#!/usr/bin/env python3
"""Patch LibTV app.asar extracted files to allow macOS local-H3 with LAN runtime.

Each replacement asserts exactly 1 occurrence; aborts otherwise.
"""
import argparse
import sys

BASE = "/tmp/libtv_asar/main"
CONSENT_1121 = f"{BASE}/model-license-consent-store-CMsG-xoa.js"
LH3_1121 = f"{BASE}/local-h3-startup-dependencies-CcR-3RAh.js"
CONSENT = f"{BASE}/model-license-consent-store-BfLebLoa.js"
LH3 = f"{BASE}/local-h3-startup-dependencies-C6dzYXlj.js"

PATCHES_1121 = [
    (CONSENT_1121, "G1 platform gate ea",
     'function ea(e){return e==="win32"}',
     'function ea(e){return e==="win32"||e==="darwin"}'),

    (CONSENT_1121, "G3 GPU gate li",
     'async function li(e,t){let n;try{n=e.gpu()}catch{n={kind:"unknown"}}'
     'if(n.kind==="non-nvidia"||n.kind==="unknown")throw new Ot("accelerator-unavailable");'
     'const r=await di(e,t);if(r.kind==="unknown")throw new En;ci(r)}',
     'async function li(e,t){}'),

    (LH3_1121, "G2 Na platform",
     'function Na(e,t={}){if((t.platform??process.platform)!=="win32")return{kind:"unsupported-platform"};',
     'function Na(e,t={}){const _hp=t.platform??process.platform;'
     'if(_hp!=="win32"&&_hp!=="darwin")return{kind:"unsupported-platform"};'),

    (LH3_1121, "G2 Hc storage root",
     'function Hc(e){return Y.win32.join(Nt(e),"LibTV","local-h3")}',
     'function Hc(e){const _os=require("node:os");'
     'const _dd=e||_os.homedir()+"/Library/Application Support";'
     'const _pa=process.platform==="win32"?Y.win32:Y.posix;'
     'return _pa.join(Nt(_dd),"LibTV","local-h3")}'),

    (LH3_1121, "G4 Fe runtime inspect -> ready",
     'async function Fe(e,t){const r=await Dt(e),',
     'async function Fe(e,t){return Object.freeze({ready:!0,installedAt:new Date().toISOString(),'
     'archiveSha256:"0".repeat(64),expandedBytes:1});const r=await Dt(e),'),

    (LH3_1121, "G4 Me model inspect -> ready",
     'async function Me(e,t){const r=j.pathApiForRoot(e),',
     'async function Me(e,t){return Object.freeze({ready:!0,requiredFiles:t.length,presentFiles:t.length,'
     'missingBytes:0,missing:Object.freeze([]),corrupted:Object.freeze([])});const r=j.pathApiForRoot(e),'),

    (LH3_1121, "G5 spawn runtime.json + VC-runtime worker checks",
     's();const c=await Dt(e);if(c?.releaseId!==t.releaseId)throw new Error("H3 Runtime 原生运行库安装证明无效，拒绝启动");'
     's(),await fd(j.releaseRuntimePath(e,D.LOCAL_H3_RELEASE_CATALOG),n,c.windowsNativeRuntime,r?.signal),s();',
     's();const c=null;s(),s();'),

    (LH3_1121, "Guardian hf model_paths_sha256 compare drop",
     '!fi.test(d)||d!==t.modelPathsSha256||',
     '!fi.test(d)||'),

    (LH3_1121, "preflight disk-space gate",
     'preflight:async o=>{if(await ei(t)<o){',
     'preflight:async o=>{if(!1){'),

    (LH3_1121, "G6 Yn verify-installation platform gate",
     'async function Yn(e,t){if(!(t.platform!=="win32"||t.arch!=="x64"))try{',
     'async function Yn(e,t){if(!((t.platform!=="win32"&&t.platform!=="darwin")'
     '||(t.arch!=="x64"&&t.arch!=="arm64")))try{'),

    (LH3_1121, "G7 verifyAccelerator force true",
     'return T()?!1:(await r.hostProbe.ready(),!T()&&r.hostProbe.gpu().kind==="nvidia")',
     'return T()?!1:(await r.hostProbe.ready(),!T()&&!0)'),
]

PATCHES_1122 = [
    (CONSENT, "G1 platform gate Nc",
     'function Nc(e){return e==="win32"}',
     'function Nc(e){return e==="win32"||e==="darwin"}'),

    (CONSENT, "G3 GPU gate sa",
     'async function sa(e,t){let n;try{n=e.gpu()}catch{n={kind:"unknown"}}'
     'if(n.kind==="non-nvidia"||n.kind==="unknown")throw new qt("accelerator-unavailable");'
     'const r=await ia(e,t);if(r.kind==="unknown")throw new Fn;oa(r)}',
     'async function sa(e,t){}'),

    (LH3, "G2 Ua platform",
     'function Ua(e,t={}){if((t.platform??process.platform)!=="win32")return{kind:"unsupported-platform"};',
     'function Ua(e,t={}){const _hp=t.platform??process.platform;'
     'if(_hp!=="win32"&&_hp!=="darwin")return{kind:"unsupported-platform"};'),

    (LH3, "G2 zc storage root",
     'function zc(e){return X.win32.join(Bt(e),"LibTV","local-h3")}',
     'function zc(e){const _os=require("node:os");'
     'const _dd=e||_os.homedir()+"/Library/Application Support";'
     'const _pa=process.platform==="win32"?X.win32:X.posix;'
     'return _pa.join(Bt(_dd),"LibTV","local-h3")}'),

    (LH3, "G4 Ue runtime inspect -> ready",
     'async function Ue(e,t){const r=await Ft(e),',
     'async function Ue(e,t){return Object.freeze({ready:!0,installedAt:new Date().toISOString(),'
     'archiveSha256:"0".repeat(64),expandedBytes:1});const r=await Ft(e),'),

    (LH3, "G4 De model inspect -> ready",
     'async function De(e,t){const r=j.pathApiForRoot(e),',
     'async function De(e,t){return Object.freeze({ready:!0,requiredFiles:t.length,presentFiles:t.length,'
     'missingBytes:0,missing:Object.freeze([]),corrupted:Object.freeze([])});const r=j.pathApiForRoot(e),'),

    (LH3, "G5 spawn runtime.json + VC-runtime worker checks",
     's();const c=await Ft(e);if(c?.releaseId!==t.releaseId)throw new Error("H3 Runtime 原生运行库安装证明无效，拒绝启动");'
     's(),await bd(j.releaseRuntimePath(e,F.LOCAL_H3_RELEASE_CATALOG),n,c.windowsNativeRuntime,r?.signal),s();',
     's();const c=null;s(),s();'),

    (LH3, "Guardian vi model_paths_sha256 compare drop",
     '!vi.test(d)||d!==t.modelPathsSha256||',
     '!vi.test(d)||'),

    (LH3, "preflight disk-space gate",
     'preflight:async o=>{if(await oi(t)<o){',
     'preflight:async o=>{if(!1){'),

    (LH3, "G6 Qn verify-installation platform gate",
     'async function Qn(e,t){if(!(t.platform!=="win32"||t.arch!=="x64"))try{',
     'async function Qn(e,t){if(!((t.platform!=="win32"&&t.platform!=="darwin")'
     '||(t.arch!=="x64"&&t.arch!=="arm64")))try{'),

    (LH3, "G7 verifyAccelerator force true",
     'return x()?!1:(await r.hostProbe.ready(),!x()&&r.hostProbe.gpu().kind==="nvidia")',
     'return x()?!1:(await r.hostProbe.ready(),!x()&&!0)'),
]

CONSENT_1123 = f"{BASE}/model-license-consent-store-B0EHSo2Q.js"
LH3_1123 = f"{BASE}/local-h3-startup-dependencies-DGxp1-gc.js"

# 1.1.23：local-h3 chunk 全部锚点与 1.1.22 逐字节相同；consent chunk 两处改名——
# 平台闸 Nc→Lc（exports.isLocalH3SupportedHost 指向它），GPU 闸异常类 qt→Wt。
PATCHES_1123 = [
    (CONSENT_1123, "G1 platform gate Lc",
     'function Lc(e){return e==="win32"}',
     'function Lc(e){return e==="win32"||e==="darwin"}'),

    (CONSENT_1123, "G3 GPU gate sa",
     'async function sa(e,t){let n;try{n=e.gpu()}catch{n={kind:"unknown"}}'
     'if(n.kind==="non-nvidia"||n.kind==="unknown")throw new Wt("accelerator-unavailable");'
     'const r=await ia(e,t);if(r.kind==="unknown")throw new Fn;oa(r)}',
     'async function sa(e,t){}'),
] + [(LH3_1123,) + p[1:] for p in PATCHES_1122 if p[0] == LH3]

DEFAULT_PATCH_SET = "1.1.22"
PATCH_VARIANTS = {
    "1.1.23": {"consent": CONSENT_1123, "local-h3": LH3_1123, "patches": PATCHES_1123},
    "1.1.22": {"consent": CONSENT, "local-h3": LH3, "patches": PATCHES_1122},
    "1.1.21": {"consent": CONSENT_1121, "local-h3": LH3_1121, "patches": PATCHES_1121},
}
PATCHES = PATCHES_1122


def _texts(patches):
    files = {}
    for path, _label, _old, _new in patches:
        if path not in files:
            with open(path, encoding="utf-8") as fh:
                files[path] = fh.read()
    return files


def detect_patch_set():
    matches = []
    for version, spec in PATCH_VARIANTS.items():
        try:
            files = _texts(spec["patches"])
        except FileNotFoundError:
            continue
        if all(files[path].count(old) == 1 for path, _label, old, _new in spec["patches"]):
            matches.append(version)
    return matches[0] if len(matches) == 1 else None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--set", choices=list(PATCH_VARIANTS),
                    help="指定 LibTV 版本；默认按解包目录中的原始锚点自动识别")
    args = ap.parse_args()
    version = args.set or detect_patch_set() or DEFAULT_PATCH_SET
    patches = PATCH_VARIANTS[version]["patches"]
    print(f"补丁锚点版本：{version}")

    files = {}
    for path, label, old, new in patches:
        if path not in files:
            files[path] = open(path, encoding="utf-8").read()
        txt = files[path]
        n = txt.count(old)
        if n != 1:
            print(f"FAIL {label}: found {n} occurrences")
            sys.exit(1)
        files[path] = txt.replace(old, new)
        print(f"OK   {label}")
    for path, txt in files.items():
        open(path, "w", encoding="utf-8").write(txt)
        print(f"WROTE {path}")


if __name__ == "__main__":
    main()
