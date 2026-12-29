#!/usr/bin/env bash
# 补丁流水线（LibTV-DESIGN.md §11.7 第 3 步）：extract → verify → patch → pack → verify → 测试
# 每次从零解包，保证不会出现「半套补丁」。产物唯一：build/app.asar.patched
#
#   ./patch/build.sh                 # 只出产物
#   ./patch/build.sh --deploy        # 装进 $LIBTV_RUN_BUNDLE（默认 /tmp/LibTV-P.app，需重启 app）
#   ./patch/build.sh --seed-bundle   # 运行副本缺失时，从 /Applications/LibTV.app 复制一份
# 例：LIBTV_RUN_BUNDLE=/tmp/LibTV-H3.app ./patch/build.sh --deploy --seed-bundle
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
ORIG="${LIBTV_ORIG:-$ROOT/vendor/app.asar.orig}"
OUT="$ROOT/build/app.asar.patched"
EXTRACT=/tmp/libtv_asar
RUN_BUNDLE="${LIBTV_RUN_BUNDLE:-/tmp/LibTV-P.app}"
SEED_BUNDLE="${LIBTV_SEED_BUNDLE:-/Applications/LibTV.app}"
VP="python3 $ROOT/patch/verify_patch.py"

DEPLOY=0; SEED=0
for a in "$@"; do
  case "$a" in
    --deploy) DEPLOY=1 ;;
    --seed-bundle) SEED=1 ;;
    *) echo "未知参数：$a"; exit 2 ;;
  esac
done

command -v npx >/dev/null || { echo "需要 npx（@electron/asar）"; exit 2; }
[[ -f "$ORIG" ]] || { echo "缺原版备份：$ORIG"; exit 2; }

if [[ $SEED -eq 1 && ! -d "$RUN_BUNDLE" ]]; then
  echo "── seed 运行副本（约 1 GB，-X 去除 provenance，避免启动后 bundle 写入 EPERM）"
  cp -R -X "$SEED_BUNDLE" "$RUN_BUNDLE"
fi

echo "── 1/6 解包（每次全新，避免叠加补丁）"
# 注意：asar 的 unpacked 约定按名字配对，所以 vendor/ 里必须有同名符号链接
#   vendor/app.asar.orig.unpacked -> /Applications/LibTV.app/Contents/Resources/app.asar.unpacked
# 否则 extract 会在读 .node 二进制时报 ENOENT。
[[ -e "$ORIG.unpacked" ]] || { echo "缺 $ORIG.unpacked（应为指向厂商 app.asar.unpacked 的符号链接）"; exit 2; }
rm -rf "$EXTRACT"
npx --yes @electron/asar extract "$ORIG" "$EXTRACT"

echo "── 2/6 打补丁前判定锚点"
$VP --dir "$EXTRACT/main" --only dir

echo "── 3/6 打补丁（任一锚点 count!=1 立即 FAIL）"
python3 "$ROOT/patch/patch_asar.py"

echo "── 4/6 打包 → $OUT"
# 必须复刻原版的 unpacked 约定：main/sentry-native-stacktrace.node 留在 asar 外
# （原生模块不能从 asar 内 dlopen；不加分支会让产物比原版大 108 KB 且 sentry 起不来）
npx --yes @electron/asar pack "$EXTRACT" "$OUT" --unpack "**/*.node"

echo "── 5/6 打补丁后判定（应全部 PATCHED）"
$VP --asar "$OUT" --only asar

if [[ $DEPLOY -eq 1 ]]; then
  [[ -f "$RUN_BUNDLE/Contents/Resources/app.asar" ]] || { echo "运行副本不存在，先 --seed-bundle"; exit 2; }
  if pgrep -f "^$RUN_BUNDLE/Contents/MacOS/LibTV Desktop$" >/dev/null; then
    echo "请先退出 $RUN_BUNDLE 再 deploy（同 bundle id 多实例时按可执行路径结束）"; exit 1
  fi
  echo "── deploy：装进 $RUN_BUNDLE"
  cp "$OUT" "$RUN_BUNDLE/Contents/Resources/app.asar"
  python3 "$ROOT/patch/patch_web.py" --app "$RUN_BUNDLE"
fi

echo "── 6/6 测试"
for t in "$ROOT"/tests/test_*.py; do
  printf '%-34s' "$(basename "$t")"
  python3 "$t" >/tmp/libtv_test_last.log 2>&1 && echo "✅" || { echo "❌（见 /tmp/libtv_test_last.log）"; exit 1; }
done

echo
echo "产物：$OUT"
echo "下一步：从 $RUN_BUNDLE 启动 LibTV（别从 /Applications 启动，那是未打补丁的原版）"
