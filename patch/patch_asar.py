#!/usr/bin/env python3
"""Patch LibTV app.asar extracted files to allow macOS local-H3 with LAN runtime.

Each replacement asserts exactly 1 occurrence; aborts otherwise.
"""
import sys

BASE = "/tmp/libtv_asar/main"
CONSENT = f"{BASE}/model-license-consent-store-CMsG-xoa.js"
LH3 = f"{BASE}/local-h3-startup-dependencies-CcR-3RAh.js"

PATCHES = [
    (CONSENT, "G1 platform gate ea",
     'function ea(e){return e==="win32"}',
     'function ea(e){return e==="win32"||e==="darwin"}'),

    (CONSENT, "G3 GPU gate li",
     'async function li(e,t){let n;try{n=e.gpu()}catch{n={kind:"unknown"}}'
     'if(n.kind==="non-nvidia"||n.kind==="unknown")throw new Ot("accelerator-unavailable");'
     'const r=await di(e,t);if(r.kind==="unknown")throw new En;ci(r)}',
     'async function li(e,t){}'),

    (LH3, "G2 Na platform",
     'function Na(e,t={}){if((t.platform??process.platform)!=="win32")return{kind:"unsupported-platform"};',
     'function Na(e,t={}){const _hp=t.platform??process.platform;'
     'if(_hp!=="win32"&&_hp!=="darwin")return{kind:"unsupported-platform"};'),

    (LH3, "G2 Hc storage root",
     'function Hc(e){return Y.win32.join(Nt(e),"LibTV","local-h3")}',
     'function Hc(e){const _os=require("node:os");'
     'const _dd=e||_os.homedir()+"/Library/Application Support";'
     'const _pa=process.platform==="win32"?Y.win32:Y.posix;'
     'return _pa.join(Nt(_dd),"LibTV","local-h3")}'),

    (LH3, "G4 Fe runtime inspect -> ready",
     'async function Fe(e,t){const r=await Dt(e),',
     'async function Fe(e,t){return Object.freeze({ready:!0,installedAt:new Date().toISOString(),'
     'archiveSha256:"0".repeat(64),expandedBytes:1});const r=await Dt(e),'),

    (LH3, "G4 Me model inspect -> ready",
     'async function Me(e,t){const r=j.pathApiForRoot(e),',
     'async function Me(e,t){return Object.freeze({ready:!0,requiredFiles:t.length,presentFiles:t.length,'
     'missingBytes:0,missing:Object.freeze([]),corrupted:Object.freeze([])});const r=j.pathApiForRoot(e),'),

    (LH3, "G5 spawn runtime.json + VC-runtime worker checks",
     's();const c=await Dt(e);if(c?.releaseId!==t.releaseId)throw new Error("H3 Runtime 原生运行库安装证明无效，拒绝启动");'
     's(),await fd(j.releaseRuntimePath(e,D.LOCAL_H3_RELEASE_CATALOG),n,c.windowsNativeRuntime,r?.signal),s();',
     's();const c=null;s(),s();'),

    (LH3, "Guardian hf model_paths_sha256 compare drop",
     '!fi.test(d)||d!==t.modelPathsSha256||',
     '!fi.test(d)||'),

    (LH3, "preflight disk-space gate",
     'preflight:async o=>{if(await ei(t)<o){',
     'preflight:async o=>{if(!1){'),

    (LH3, "G6 Yn verify-installation platform gate",
     'async function Yn(e,t){if(!(t.platform!=="win32"||t.arch!=="x64"))try{',
     'async function Yn(e,t){if(!((t.platform!=="win32"&&t.platform!=="darwin")'
     '||(t.arch!=="x64"&&t.arch!=="arm64")))try{'),

    (LH3, "G7 verifyAccelerator force true",
     'return T()?!1:(await r.hostProbe.ready(),!T()&&r.hostProbe.gpu().kind==="nvidia")',
     'return T()?!1:(await r.hostProbe.ready(),!T()&&!0)'),
]
def main():
    files = {}
    for path, label, old, new in PATCHES:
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
