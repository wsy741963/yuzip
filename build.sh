#!/bin/bash
# Build the yuzip FPK packages from src/.
#
#   ./build.sh              build x86_64 + aarch64 packages into dist/
#   ./build.sh --clean      remove dist/ output first
#   ./build.sh --deps-only  only download/extract third-party binaries
#
# Requirements: bash, curl, tar, xz, python3 with Pillow, and the fnOS
# `fnpack` tool (see README for how to obtain it).
set -euo pipefail
cd "$(dirname "$0")"

ROOT=$PWD
VERSION=$(grep -E '^version' src/manifest | head -1 | cut -d= -f2 | tr -d ' ')
SEVENZ_VER=26.06
SDK_PKG=@trimjs/web-app
SDK_VER=0.7.0
FNOS_PYTHON=/var/apps/python312/target/bin

PY=${YUZIP_PY:-$(command -v python3 || true)}
FNPACK=${FNPACK:-$ROOT/workdir/fnpack}
DEPS=$ROOT/workdir/deps

log() { printf '\033[1;34m==>\033[0m %s\n' "$*" >&2; }
die() { printf '\033[1;31merror:\033[0m %s\n' "$*" >&2; exit 1; }

[ -n "$PY" ] || die "python3 not found; set YUZIP_PY"
"$PY" -c 'import PIL' 2>/dev/null || die "Pillow missing for $PY (pip install pillow, or set YUZIP_PY)"
[ -x "$FNPACK" ] || die "fnpack not found at $FNPACK (set FNPACK=/path/to/fnpack)"

if [ "${1:-}" = "--clean" ]; then
  log "removing dist/"
  rm -f dist/yuzip-*.fpk
fi
mkdir -p dist "$DEPS"

# ---------------------------------------------------------------- dependencies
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

SEVENZ_X64=$(fetch_sevenz x64)
SEVENZ_ARM64=$(fetch_sevenz arm64)
TRIMJS=$(fetch_sdk)
log "dependencies ready"

if [ "${1:-}" = "--deps-only" ]; then
  echo "7zzs x64:   $SEVENZ_X64/7zzs"
  echo "7zzs arm64: $SEVENZ_ARM64/7zzs"
  echo "trimjs:     $TRIMJS"
  exit 0
fi

# ---------------------------------------------------------------------- stages
# stage-<arch>/ is the fnpack project layout (manifest, cmd/, config/, app/,
# ICON*.PNG). It is generated here and not tracked in git.
make_stage() {
  local st=$ROOT/stage-$1 platform=$2 sevenz=$3
  log "staging $st (platform=$platform)"

  rm -rf "$st"
  mkdir -p "$st"/{app/bin,app/ui/images,app/www/vendor,config,wizard,i18n}
  cp -R template/cmd "$st/cmd"
  # Localisation strings (display_name/desc/changelog placeholders in manifest).
  # fnpack requires i18n/ to contain at least an en or en-US file.
  install -m 644 src/i18n/en-US   "$st/i18n/en-US"
  install -m 644 src/i18n/zh-CN   "$st/i18n/zh-CN"
  find "$st/cmd" -type f -exec chmod 755 {} +
  cp src/../template/wizard/.keep "$st/wizard/.keep" 2>/dev/null || true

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

  sed "s/^platform *=.*/platform              = $platform/" src/manifest > "$st/manifest"
  chmod 644 "$st/manifest"

  "$PY" src/gen_icon.py "$st" >/dev/null
  find "$st" -name '.DS_Store' -print0 | xargs -0 rm -f
}

make_stage x86   x86   "$SEVENZ_X64"
make_stage arm   arm   "$SEVENZ_ARM64"

# ---------------------------------------------------------------------- build
# fnpack signs automatically with the certificate imported via
# `fnpack cert import`. If none is configured, fall back to --nosign (debug).
# Set YUZIP_NOSIGN=1 to force an unsigned build regardless.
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
  rm -f yuzip.fpk
  "$FNPACK" build -d "$st" $SIGN_OPT >/dev/null
  [ -s yuzip.fpk ] || die "fnpack produced no package for $arch"
  mv yuzip.fpk "dist/yuzip-${VERSION}-${arch}.fpk"
  log "built dist/yuzip-${VERSION}-${arch}.fpk"
}

build_one stage-x86 x86
build_one stage-arm arm

echo
ls -lh dist/*.fpk
