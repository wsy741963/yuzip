#!/bin/bash
# 从 src/ 构建 YuZip 的 FPK 安装包。
#
#   ./build.sh             构建 x86_64 + aarch64 两个包到 dist/
#   ./build.sh --clean     先清理 dist/ 里的旧产物
#   ./build.sh --deps-only 只下载/解压第三方二进制依赖
#
# 依赖：bash、curl、tar、xz、python3，以及 fnOS 的
# `fnpack` 工具（获取方式见 README）。
set -euo pipefail
cd "$(dirname "$0")"

ROOT=$PWD
VERSION=$(grep -E '^version' src/manifest | head -1 | cut -d= -f2 | tr -d ' ')
SEVENZ_VER=26.06
SDK_PKG=@trimjs/web-app
SDK_VER=0.7.0
# 内置 Python 运行时（python-build-standalone，纯标准库够用）。
PYSTANDALONE_TAG=20261201
PYSTANDALONE_VER=3.12.16

PY=${YUZIP_PY:-$(command -v python3 || true)}
FNPACK=${FNPACK:-$ROOT/workdir/fnpack}
DEPS=$ROOT/workdir/deps

log() { printf '\033[1;34m==>\033[0m %s\n' "$*" >&2; }
die() { printf '\033[1;31merror:\033[0m %s\n' "$*" >&2; exit 1; }

[ -n "$PY" ] || die "python3 not found; set YUZIP_PY"
[ -x "$FNPACK" ] || die "fnpack not found at $FNPACK (set FNPACK=/path/to/fnpack)"

if [ "${1:-}" = "--clean" ]; then
  log "removing dist/"
  rm -f dist/com.yu.yuzip-*.fpk dist/[Yy]u[Zz]ip-*.fpk
fi
mkdir -p dist "$DEPS"

# ---------------------------------------------------------------- 依赖
fetch_sevenz() {
  local arch=$1
  local tarball=$DEPS/7z-${SEVENZ_VER}-${arch}.tar.xz
  if [ ! -s "$tarball" ]; then
    log "downloading 7-Zip ${SEVENZ_VER} (${arch})"
    curl -fsSL --retry 3 -o "$tarball.part" \
      "https://github.com/ip7z/7zip/releases/download/${SEVENZ_VER}/7z${SEVENZ_VER/./}-linux-${arch}.tar.xz" \
      || curl -fsSL --retry 3 -o "$tarball.part" \
        "https://www.7-zip.org/a/7z$(echo $SEVENZ_VER | tr -d .)-linux-${arch}.tar.xz"
    mv "$tarball.part" "$tarball"
  fi
  local out=$DEPS/7z-${SEVENZ_VER}-${arch}
  [ -x "$out/7zzs" ] || { mkdir -p "$out"; tar -xJf "$tarball" -C "$out" 7zzs License.txt; }
  [ -x "$out/7zzs" ] || die "7zzs missing in $tarball"
  echo "$out"
}

fetch_sdk() {
  local tgz=$DEPS/trimjs-web-app-${SDK_VER}.tgz out=$DEPS/trimjs-${SDK_VER}
  if [ ! -s "$tgz" ]; then
    log "downloading ${SDK_PKG}@${SDK_VER}"
    curl -fsSL --retry 3 -o "$tgz.part" \
      "https://registry.npmjs.org/${SDK_PKG}/-/${SDK_PKG##*/}-${SDK_VER}.tgz"
    mv "$tgz.part" "$tgz"
  fi
  [ -s "$out/package/dist/index.js" ] || { mkdir -p "$out"; tar -xzf "$tgz" -C "$out"; }
  [ -s "$out/package/dist/index.js" ] || die "SDK bundle missing in $tgz"
  echo "$out/package/dist/index.js"
}

# 下载并裁剪自包含 Python 运行时，供 FPK 内置（去掉 install_dep_apps 依赖）。
# 每个架构只能放对应平台的二进制，故 x86/arm 分别处理。
fetch_python() {
  local arch=$1
  local tarball=$DEPS/python/cpython-${PYSTANDALONE_VER}+${PYSTANDALONE_TAG}-${arch}-unknown-linux-gnu-install_only_stripped.tar.gz
  local raw=$DEPS/python/raw-${arch}
  local trimmed=$DEPS/python/trim-${arch}
  if [ ! -s "$tarball" ]; then
    log "downloading python-build-standalone (${arch})"
    mkdir -p "$DEPS/python"
    curl -fsSL --retry 3 -o "$tarball.part" \
      "https://github.com/astral-sh/python-build-standalone/releases/download/${PYSTANDALONE_TAG}/$(basename "$tarball")"
    mv "$tarball.part" "$tarball"
  fi
  if [ ! -x "$trimmed/bin/python3.12" ]; then
    mkdir -p "$raw"
    tar -xzf "$tarball" -C "$raw" --strip-components=1
    # 裁剪脚本的进度输出走 stderr，避免污染命令替换返回的目录路径。
    "$PY" tools/trim_python.py "$raw" "$trimmed" >&2
  fi
  echo "$trimmed"
}

SEVENZ_X64=$(fetch_sevenz x64)
SEVENZ_ARM64=$(fetch_sevenz arm64)
TRIMJS=$(fetch_sdk)
PY_X64=$(fetch_python x86_64)
PY_ARM64=$(fetch_python aarch64)
log "dependencies ready"

if [ "${1:-}" = "--deps-only" ]; then
  echo "7zzs x64:   $SEVENZ_X64/7zzs"
  echo "7zzs arm64: $SEVENZ_ARM64/7zzs"
  echo "trimjs:     $TRIMJS"
  echo "python x64: $PY_X64"
  echo "python arm: $PY_ARM64"
  exit 0
fi

# ---------------------------------------------------------------------- 暂存目录
# stage-<arch>/ 是 fnpack 要求的项目布局（manifest、cmd/、config/、app/、
# ICON*.PNG）。它在这里生成，不纳入 git 管理。
make_stage() {
  local st=$ROOT/stage-$1 platform=$2 sevenz=$3 pyruntime=$4
  local icondir=$ROOT/src/icons
  log "staging $st (platform=$platform)"

  rm -rf "$st"
  mkdir -p "$st"/{app/bin,app/ui/images,app/www/vendor,config,wizard}
  cp -R template/cmd "$st/cmd"
  # 注意：不放 i18n/ 目录。manifest 字段用硬编码字面值；${common.*} 占位符
  # + i18n/ 机制没有官方文档，且会导致 fnOS 手机 App 安装失败。
  # 为兼容性起见，这里保持字面值。
  find "$st/cmd" -type f -exec chmod 755 {} +
  # 卸载向导：让用户在卸载时选择「保留配置」还是「删除配置」。
  install -m 644 template/wizard/uninstall "$st/wizard/uninstall"

  install -m 644 src/server.py        "$st/app/server.py"
  install -m 644 src/app.js           "$st/app/www/app.js"
  install -m 644 src/index.html       "$st/app/www/index.html"
  install -m 644 src/style.css        "$st/app/www/style.css"
  install -m 644 "$TRIMJS"            "$st/app/www/vendor/trimjs.js"
  install -m 755 src/cmd-main         "$st/cmd/main"
  install -m 644 src/ui-config.json   "$st/app/ui/config"
  install -m 644 src/privilege.json   "$st/config/privilege"
  install -m 644 src/resource.json    "$st/config/resource"

  install -m 755 "$sevenz/7zzs"             "$st/app/bin/7zzs"
  install -m 644 "$sevenz/License.txt"      "$st/app/bin/7z-License.txt"

  # 内置 Python 运行时：fnpack 只打包 app/ 等已知目录，app/ 内容会在安装时
  # 平铺到应用根目录，因此放到 app/runtime/，安装后即 $TRIM_APPDEST/runtime/。
  mkdir -p "$st/app/runtime"
  cp -R "$pyruntime"/bin "$pyruntime"/lib "$st/app/runtime/"
  find "$st/app/runtime" -type f -exec chmod 644 {} +
  chmod 755 "$st/app/runtime/bin/python3.12"

  sed "s/^platform *=.*/platform              = $platform/" src/manifest > "$st/manifest"
  chmod 644 "$st/manifest"

  # 图标不再由脚本生成：直接取 src/icons/ 下自备的静态图标（ICON.PNG=64px、
  # ICON_256.PNG=256px 两个文件），拷到打包工具与运行时引用的 6 个固定位置
  # （icon_64/icon_256 与 ICON 同尺寸，直接复制同源文件，不用准备 4 份）。
  install -m 644 "$icondir/ICON.PNG"        "$st/ICON.PNG"
  install -m 644 "$icondir/ICON_256.PNG"    "$st/ICON_256.PNG"
  install -d "$st/app/ui/images" "$st/app/www/images"
  install -m 644 "$icondir/ICON.PNG"        "$st/app/ui/images/icon_64.png"
  install -m 644 "$icondir/ICON_256.PNG"    "$st/app/ui/images/icon_256.png"
  install -m 644 "$icondir/ICON.PNG"        "$st/app/www/images/icon_64.png"
  install -m 644 "$icondir/ICON_256.PNG"    "$st/app/www/images/icon_256.png"
  find "$st" -name '.DS_Store' -print0 | xargs -0 rm -f
}

make_stage x86   x86   "$SEVENZ_X64"   "$PY_X64"
make_stage arm   arm   "$SEVENZ_ARM64" "$PY_ARM64"

# ---------------------------------------------------------------------- 构建
# fnpack 会自动用 `fnpack cert import` 导入的证书签名。若未配置证书，
# 则退回 --nosign（调试包）。设置 YUZIP_NOSIGN=1 可强制构建未签名包。
CERT_STATUS=$("$FNPACK" cert status 2>&1 || true)
if [ -n "${YUZIP_NOSIGN:-}" ] || printf '%s' "$CERT_STATUS" | grep -q "not configured"; then
  SIGN_OPT="--nosign"
  log "building UNSIGNED packages (no developer certificate / YUZIP_NOSIGN set)"
else
  SIGN_OPT=""
  log "building SIGNED packages with the imported developer certificate"
fi

build_one() {
  local st=$1 arch=$2
  rm -f ./*.fpk
  "$FNPACK" build -d "$st" $SIGN_OPT >/dev/null
  # fnpack 用 appname 命名产物（com.yu.yuzip.fpk）；取实际生成的文件。
  local out
  out=$(ls -t ./*.fpk 2>/dev/null | head -1)
  [ -n "$out" ] && [ -s "$out" ] || die "fnpack produced no package for $arch"
  mv "$out" "dist/com.yu.yuzip-${VERSION}-${arch}.fpk"
  log "built dist/com.yu.yuzip-${VERSION}-${arch}.fpk"
}

build_one stage-x86 x86
build_one stage-arm arm

echo
ls -lh dist/*.fpk
