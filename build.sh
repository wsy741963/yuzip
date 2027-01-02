#!/bin/bash
# 从 src/ 构建 YuZip 的 FPK 安装包。
#
#   ./build.sh             构建 x86_64 + aarch64 两个包到 dist/
#   ./build.sh --clean     先清理 dist/ 里的旧产物
#   ./build.sh --deps-only 只下载/解压第三方二进制依赖
#
# 可选环境变量：
#   YUZIP_ARCHS=x86        只构建指定架构（空格分隔，如 "x86" 或 "x86 arm"；默认两个都构建）
#   YUZIP_SMOKE=1          Linux 下对未签名 x86 产物运行 tools/smoke_fpk.py 完整冒烟
#                          （构建完成会自动做轻量整包自检；完整冒烟需服务启动，仅 Linux 支持）
#
# 依赖：bash、curl、tar、xz、python3；fnpack 默认按 deps.lock.sh 自动下载并校验哈希。
set -euo pipefail
cd "$(dirname "$0")"

ROOT=$PWD
VERSION=$(grep -E '^version' src/manifest | head -1 | cut -d= -f2 | tr -d ' ')
# 第三方依赖版本/校验和统一来自 deps.lock.sh（与 CI 同一份），避免双份漂移。
source "$ROOT/deps.lock.sh"
# 从 PYSTANDALONE_VER 派生运行时次版本（升级只改 deps.lock.sh）。
PY_MINOR="${PYSTANDALONE_VER%.*}"
SEVENZ_VER="${YUZIP_7Z_VER:-$SEVENZ_VER}"

file_sha() {
  local file=$1
  if command -v sha256sum >/dev/null 2>&1; then
    sha256sum "$file" | cut -d' ' -f1
  else
    shasum -a 256 "$file" | cut -d' ' -f1
  fi
}

verify_sha() {
  local file=$1 want=$2 got
  got=$(file_sha "$file")
  [ "$got" = "$want" ] || { rm -f "$file"; die "sha256 mismatch for $file: $got != $want"; }
}

# 下载并校验单个文件（URL 依次回退）；缓存损坏或内容不符时重下一次，仍失败则 die。
fetch_file() {
  local dest=$1 sha=$2 got attempt url
  shift 2
  for attempt in 1 2; do
    if [ -s "$dest" ]; then
      got=$(file_sha "$dest")
      [ "$got" = "$sha" ] && return 0
      log "cached file sha256 mismatch, redownloading: $dest"
      rm -f "$dest"
    fi
    for url in "$@"; do
      if curl -fsSL --retry 3 -o "$dest.part" "$url"; then
        mv "$dest.part" "$dest"
        break
      fi
    done
    if [ ! -s "$dest" ]; then
      rm -f "$dest.part"
      die "download failed: $dest"
    fi
    got=$(file_sha "$dest")
    [ "$got" = "$sha" ] && return 0
    log "downloaded file sha256 mismatch, retrying: $dest"
    rm -f "$dest"
  done
  die "sha256 mismatch for $dest: $got != $sha"
}

cache_stamp_ok() {
  local dir=$1 sha=$2 marker=$3
  [ -s "$dir/$marker" ] && [ "$(cat "$dir/$marker" 2>/dev/null)" = "$sha" ]
}

copy_tree() {
  # 优先写时复制（APFS clone / reflink），不支持时回退普通递归复制。
  if cp -Rc "$1" "$2" 2>/dev/null; then return 0; fi
  if cp -R --reflink=auto "$1" "$2" 2>/dev/null; then return 0; fi
  cp -R "$1" "$2"
}

PY=${YUZIP_PY:-$(command -v python3 || true)}
FNPACK=${FNPACK:-}
DEPS=$ROOT/workdir/deps

log() { printf '\033[1;34m==>\033[0m %s\n' "$*" >&2; }
die() { printf '\033[1;31merror:\033[0m %s\n' "$*" >&2; exit 1; }

# 参数校验先于一切构建动作。
case "${1:-}" in
  ""|--clean|--deps-only) ;;
  *) die "unknown option: $1（用法：./build.sh [--clean|--deps-only]）" ;;
esac

[ -n "$PY" ] || die "python3 not found; set YUZIP_PY"

ARCHS="${YUZIP_ARCHS:-x86 arm}"
[[ "$ARCHS" =~ ^[[:blank:]]*(x86|arm)([[:blank:]]+(x86|arm))*[[:blank:]]*$ ]] || die "YUZIP_ARCHS expects x86 or arm"
ARCHS=${ARCHS//$'\t'/ }
ARCHS=$(printf '%s\n' $ARCHS | awk '!seen[$0]++' | tr '\n' ' ')
if [ "${1:-}" = "--clean" ]; then
  log "removing dist/ and stale root fpk of this package"
  rm -f dist/com.yu.yuzip-*.fpk
  # 只清本包名前缀在根目录的历史残留，不动其它 .fpk。
  rm -f "$ROOT"/com.yu.yuzip-*.fpk
fi
mkdir -p dist "$DEPS"

FPK_TMPDIR=""
cleanup_fpk_tmp() {
  if [ -n "$FPK_TMPDIR" ] && [ -d "$FPK_TMPDIR" ]; then
    case "$FPK_TMPDIR" in "$DEPS"/fpk-out.*) rm -rf "$FPK_TMPDIR" ;; esac
  fi
}
trap cleanup_fpk_tmp EXIT

fnpack_host_suffix() {
  case "$(uname -s)-$(uname -m)" in
    Linux-x86_64) echo linux-amd64 ;;
    Linux-arm64|Linux-aarch64) echo linux-arm ;;
    Darwin-arm64) echo darwin-arm64 ;;
    Darwin-x86_64) echo darwin-amd64 ;;
    *) return 1 ;;
  esac
}

ensure_fnpack() {
  local suffix sha bin got
  suffix=$(fnpack_host_suffix) || die "fnpack 无对应宿主平台版本：$(uname -s)/$(uname -m)"
  case "$suffix" in
    linux-amd64) sha=$SHA_FNPACK_LINUX_AMD64 ;;
    linux-arm) sha=$SHA_FNPACK_LINUX_ARM ;;
    darwin-amd64) sha=$SHA_FNPACK_DARWIN_AMD64 ;;
    darwin-arm64) sha=$SHA_FNPACK_DARWIN_ARM64 ;;
  esac
  # 显式指定 FNPACK 也须与锁定哈希一致，但不删除用户自己的文件。
  if [ -n "$FNPACK" ]; then
    [ -f "$FNPACK" ] || die "FNPACK 指定的文件不存在：$FNPACK"
    got=$(file_sha "$FNPACK")
    [ "$got" = "$sha" ] || die "fnpack 与 deps.lock.sh 锁定版本（${FNPACK_VER}）不一致：${FNPACK}（不设 FNPACK 可自动使用锁定版本）"
    [ -x "$FNPACK" ] || chmod +x "$FNPACK"
    return 0
  fi
  mkdir -p "$DEPS/fnpack"
  bin="$DEPS/fnpack/fnpack-${FNPACK_VER}-${suffix}"
  [ -s "$bin" ] || log "downloading fnpack ${FNPACK_VER} ($suffix)"
  fetch_file "$bin" "$sha" "https://static2.fnnas.com/fnpack/fnpack-${FNPACK_VER}-${suffix}"
  verify_sha "$bin" "$sha"
  chmod +x "$bin"
  FNPACK=$bin
}

fetch_sevenz() {
  local arch=$1
  local out=$DEPS/7z-${SEVENZ_VER}-${arch}
  local tarball=$DEPS/7z-${SEVENZ_VER}-${arch}.tar.xz
  # 覆盖 YUZIP_7Z_VER 时可用 YUZIP_7Z_SHA 或分架构 YUZIP_7Z_SHA_X64 / YUZIP_7Z_SHA_ARM64 指定对应包 SHA256。
  local sha=${YUZIP_7Z_SHA_X64:-${YUZIP_7Z_SHA:-$SHA_7Z_X64}}
  [ "$arch" = arm64 ] && sha=${YUZIP_7Z_SHA_ARM64:-${YUZIP_7Z_SHA:-$SHA_7Z_ARM64}}
  [ -s "$tarball" ] || log "downloading 7-Zip ${SEVENZ_VER} (${arch})"
  fetch_file "$tarball" "$sha" \
    "https://github.com/ip7z/7zip/releases/download/${SEVENZ_VER}/7z${SEVENZ_VER//./}-linux-${arch}.tar.xz" \
    "https://www.7-zip.org/a/7z${SEVENZ_VER//./}-linux-${arch}.tar.xz"
  verify_sha "$tarball" "$sha"
  if ! cache_stamp_ok "$out" "$sha" 7zzs.sha || [ ! -s "$out/7zzs" ]; then
    mkdir -p "$out"
    tar -xJf "$tarball" -C "$out" 7zzs License.txt
    printf '%s\n' "$sha" > "$out/7zzs.sha"
  fi
  [ -s "$out/7zzs" ] || die "7zzs missing in $tarball"
  echo "$out"
}

fetch_fncli() {
  local arch=$1 sha=$SHA_FNCLI_X64
  [ "$arch" = arm64 ] && sha=$SHA_FNCLI_ARM64
  local name="fnos-cli-$FNCLI_VER-linux-$arch.gz" src=fnnas-labs/fnos-cli-skill
  local dir="$DEPS/fnos-cli-$FNCLI_VER"
  mkdir -p "$dir"
  fetch_file "$dir/$name" "$sha" \
    "https://github.com/$src/releases/download/v$FNCLI_VER/$name" \
    "https://registry.npmmirror.com/-/binary/fnos-cli/v$FNCLI_VER/$name"
  verify_sha "$dir/$name" "$sha"
  if ! cache_stamp_ok "$dir" "$sha" "$arch.sha" || [ ! -s "$dir/$arch" ]; then
    gzip -dc "$dir/$name" > "$dir/$arch.part"
    mv "$dir/$arch.part" "$dir/$arch"
    printf '%s\n' "$sha" > "$dir/$arch.sha"
  fi
  for name in LICENSE THIRD_PARTY_NOTICES.txt; do
    sha=$SHA_FNCLI_LICENSE
    [ "$name" = THIRD_PARTY_NOTICES.txt ] && sha=$SHA_FNCLI_NOTICES
    fetch_file "$dir/$name" "$sha" "https://raw.githubusercontent.com/$src/$FNCLI_DOC_REV/$name"
    verify_sha "$dir/$name" "$sha"
  done
}

fetch_sdk() {
  local tgz=$DEPS/trimjs-web-app-${SDK_VER}.tgz out=$DEPS/trimjs-${SDK_VER}
  [ -s "$tgz" ] || log "downloading ${SDK_PKG}@${SDK_VER}"
  fetch_file "$tgz" "$SHA_TRIMJS" \
    "https://registry.npmjs.org/${SDK_PKG}/-/${SDK_PKG##*/}-${SDK_VER}.tgz"
  verify_sha "$tgz" "$SHA_TRIMJS"
  if ! cache_stamp_ok "$out" "$SHA_TRIMJS" index.js.sha || [ ! -s "$out/package/dist/index.js" ]; then
    mkdir -p "$out"
    tar -xzf "$tgz" -C "$out"
    printf '%s\n' "$SHA_TRIMJS" > "$out/index.js.sha"
  fi
  [ -s "$out/package/dist/index.js" ] || die "SDK bundle missing in $tgz"
  echo "$out/package/dist/index.js"
}

# 自包含 Python；每个架构仅用对应平台二进制。
fetch_python() {
  local arch=$1
  local tarball=$DEPS/python/cpython-${PYSTANDALONE_VER}+${PYSTANDALONE_TAG}-${arch}-unknown-linux-gnu-install_only_stripped.tar.gz
  local raw=$DEPS/python/raw-${arch}
  local trimmed=$DEPS/python/trim-${arch}
  local sha=$SHA_PY_X64
  [ "$arch" = aarch64 ] && sha=$SHA_PY_ARM64
  mkdir -p "$DEPS/python"
  [ -s "$tarball" ] || log "downloading python-build-standalone (${arch})"
  fetch_file "$tarball" "$sha" \
    "https://github.com/astral-sh/python-build-standalone/releases/download/${PYSTANDALONE_TAG}/$(basename "$tarball")"
  verify_sha "$tarball" "$sha"
  # 缓存需随版本/裁剪脚本/校验和失效；否则升级 Python 或改 trim_python.py 后仍静默用旧运行时。
  local stamp=$trimmed/.trim-stamp
  local want="$PYSTANDALONE_VER|$PYSTANDALONE_TAG|$sha|$(file_sha tools/trim_python.py)"
  if [ ! -s "$trimmed/bin/python${PY_MINOR}" ] || [ "$(cat "$stamp" 2>/dev/null || true)" != "$want" ]; then
    rm -rf "$trimmed"
    # 解包前先清旧解包残留，且限定为预期的 workdir 子目录。
    [ -n "$raw" ] && [ "$raw" = "$DEPS/python/raw-$arch" ] || die "invalid python raw dir: $raw"
    rm -rf "$raw"
    mkdir -p "$raw"
    tar -xzf "$tarball" -C "$raw" --strip-components=1
    # 进度走 stderr，免污染命令替换返回值。
    "$PY" tools/trim_python.py "$raw" "$trimmed" >&2
    printf '%s\n' "$want" > "$stamp"
  fi
  echo "$trimmed"
}

aes_arch_ok() {
  local file=$1 want=$2
  "$PY" - "$file" "$want" <<'PY'
import struct, sys
path, want = sys.argv[1], sys.argv[2]
try:
    with open(path, "rb") as f:
        head = f.read(20)
except OSError:
    sys.exit(1)
if len(head) < 20 or head[:4] != b"\x7fELF" or head[4] != 2 or head[5] != 1:
    sys.exit(1)
machine = struct.unpack("<H", head[18:20])[0]
expected = {"x64": 62, "arm64": 183}[want]
sys.exit(0 if machine == expected else 1)
PY
}

# 源码与编译参数聚合哈希：target triple + RUSTFLAGS/profile 环境变量 + 排序后的 src/**/*.rs、Cargo.toml、Cargo.lock。
aes_source_hash() {
  local triple=$1
  (
    cd "$ROOT/rust/yuzip-aes"
    printf '%s\n' "$triple"
    if command -v rustc >/dev/null 2>&1; then rustc --version; else printf '%s\n' 'rustc-unavailable'; fi
    # 编译参数影响产物，纳入 stamp 防同机不同 flags 复用旧库；未设置按空值处理。
    for name in RUSTFLAGS CARGO_ENCODED_RUSTFLAGS CARGO_BUILD_RUSTFLAGS CARGO_PROFILE \
      CARGO_PROFILE_RELEASE_OPT_LEVEL CARGO_PROFILE_RELEASE_LTO CARGO_PROFILE_RELEASE_CODEGEN_UNITS \
      CARGO_PROFILE_RELEASE_DEBUG CARGO_PROFILE_RELEASE_PANIC CARGO_PROFILE_RELEASE_STRIP \
      CARGO_PROFILE_RELEASE_RUSTFLAGS; do
      printf '%s=%s\n' "$name" "${!name:-}"
    done
    find src -type f -name '*.rs' | LC_ALL=C sort | while IFS= read -r f; do
      printf '%s  %s\n' "$(file_sha "$f")" "$f"
    done
    for f in Cargo.toml Cargo.lock; do
      [ ! -f "$f" ] || printf '%s  %s\n' "$(file_sha "$f")" "$f"
    done
  ) | { if command -v sha256sum >/dev/null 2>&1; then sha256sum; else shasum -a 256; fi; } | cut -d' ' -f1
}

# 仅在真正执行 cargo 构建前调用；缓存命中不做交叉工具链阻断。
aes_cross_precheck() {
  local triple=$1 host alt env_key linker
  host=$(rustc -vV 2>/dev/null | sed -n 's/^host: //p' | head -1)
  if [ -z "$host" ] || [ "$host" = "$triple" ]; then return 0; fi
  if command -v rustup >/dev/null 2>&1; then
    rustup target list --installed 2>/dev/null | grep -Fxq "$triple" \
      || die "缺少 Rust 交叉目标 ${triple}，请先执行：rustup target add $triple"
  fi
  alt=${triple/-unknown-/-}
  env_key="CARGO_TARGET_$(printf '%s' "${triple//-/_}" | tr '[:lower:]' '[:upper:]')_LINKER"
  linker=${!env_key:-}
  if [ -z "$linker" ]; then
    for cand in "$alt-gcc" "$triple-gcc"; do
      if command -v "$cand" >/dev/null 2>&1; then linker=$cand; break; fi
    done
  fi
  if [ -z "$linker" ] || ! command -v "${linker%% *}" >/dev/null 2>&1; then
    local pkg=gcc-aarch64-linux-gnu
    case "$triple" in x86_64-*) pkg=gcc-x86-64-linux-gnu ;; esac
    die "交叉编译 $triple 缺少 C linker（需 $alt-gcc 或设置 ${env_key}）；Debian/Ubuntu 安装：sudo apt-get install ${pkg}（macOS 交叉 Linux 建议用 Linux 容器/虚拟机，并先 rustup target add ${triple}）"
  fi
  export "$env_key=$linker"
}

prepare_aes_lib() {
  local arch=$1 cpu=x64 dir dest built triple stamp want
  [ "$arch" = arm ] && cpu=arm64
  [ "$cpu" = arm64 ] && triple=aarch64-unknown-linux-gnu || triple=x86_64-unknown-linux-gnu
  dir="$DEPS/yuzip-aes/lib/$cpu"
  dest="$dir/libyuzip_aes.so"
  stamp="$dest.stamp"
  want=$(aes_source_hash "$triple")
  if [ -s "$dest" ] && [ -f "$stamp" ] \
     && [ "$(cat "$stamp" 2>/dev/null || true)" = "$want" ] && aes_arch_ok "$dest" "$cpu"; then
    log "reusing yuzip-aes native kernel ($cpu, stamp match)"
  else
    mkdir -p "$dir"
    built="$ROOT/rust/yuzip-aes/target/$triple/release/libyuzip_aes.so"
    if command -v cargo >/dev/null 2>&1; then
      aes_cross_precheck "$triple"
      log "building yuzip-aes native kernel ($cpu)"
      (cd "$ROOT/rust/yuzip-aes" && cargo build --release --locked --target "$triple") >&2 || die "yuzip-aes build failed"
      [ -s "$built" ] || die "yuzip-aes build output missing: $built"
      aes_arch_ok "$built" "$cpu" || die "yuzip-aes library architecture mismatch: expected $cpu"
      cp "$built" "$dest"
      printf '%s\n' "$want" > "$stamp"
    elif [ -s "$dest" ] && [ -f "$stamp" ]; then
      die "yuzip-aes 源码已变更，缓存 stamp 与当前源码不一致：${dest}；且未找到 cargo，请安装 Rust 工具链重编（切勿用旧内核打包）"
    elif [ -s "$dest" ]; then
      die "yuzip-aes 旧缓存缺少 stamp（来源版本未知，不再静默复用）：${dest}；请安装 cargo 重编或删除该缓存后重试"
    else
      die "missing yuzip-aes native library: $dest (build rust/yuzip-aes with cargo before packaging)"
    fi
  fi
  if [ "$arch" = arm ]; then AES_LIB_ARM64=$dest; else AES_LIB_X64=$dest; fi
}

SEVENZ_X64="" PY_X64="" SEVENZ_ARM64="" PY_ARM64=""
case " $ARCHS " in *" x86 "*) SEVENZ_X64=$(fetch_sevenz x64); PY_X64=$(fetch_python x86_64) ;; esac
case " $ARCHS " in *" arm "*) SEVENZ_ARM64=$(fetch_sevenz arm64); PY_ARM64=$(fetch_python aarch64) ;; esac
[ -z "$SEVENZ_X64" ] || fetch_fncli x64
[ -z "$SEVENZ_ARM64" ] || fetch_fncli arm64
TRIMJS=$(fetch_sdk)
# SDK 双来源门禁：SHA_TRIMJS 锁的是 tarball，这里比对解压后的 JS 与仓库 vendor 文件是否一致。
[ "$(file_sha "$TRIMJS")" = "$(file_sha "$ROOT/src/vendor/trimjs.js")" ] \
  || die "SDK 解压出的 index.js 与 src/vendor/trimjs.js 不一致（SDK ${SDK_VER}）；请同步更新 vendor 文件或锁定 SDK 版本"
ensure_fnpack
log "dependencies ready"

if [ "${1:-}" = "--deps-only" ]; then
  [ -z "$SEVENZ_X64" ] || echo "7zzs x64:   $SEVENZ_X64/7zzs"
  [ -z "$SEVENZ_ARM64" ] || echo "7zzs arm64: $SEVENZ_ARM64/7zzs"
  echo "trimjs:     $TRIMJS"
  echo "fnpack:     $FNPACK"
  [ -z "$PY_X64" ] || echo "python x64: $PY_X64"
  [ -z "$PY_ARM64" ] || echo "python arm: $PY_ARM64"
  exit 0
fi

AES_LIB_X64="" AES_LIB_ARM64=""
case " $ARCHS " in *" x86 "*) prepare_aes_lib x86 ;; esac
case " $ARCHS " in *" arm "*) prepare_aes_lib arm ;; esac

# 打包前校验 manifest/i18n 同步与 app.js 一致性，防直接改生成物导致漂移（同 CI）。
log "checking manifest/i18n sync"
"$PY" "$ROOT/tools/check_i18n.py"
log "checking app.js is in sync with app_modules/"
"$PY" "$ROOT/tools/build_appjs.py" --check

# stage-<arch>/ 为 fnpack 要求布局，产物不入库。
make_stage() {
  local st=$ROOT/stage-$1 platform=$2 sevenz=$3 pyruntime=$4
  local icondir=$ROOT/src/icons
  log "staging $st (platform=$platform)"

  rm -rf "$st"
  mkdir -p "$st"/{app/bin,app/ui/images,app/www/vendor,config,wizard}
  cp -R template/cmd "$st/cmd"
  # 不放 i18n：${common.*} 会致手机 App 安装失败。
  find "$st/cmd" -type f -exec chmod 755 {} +
  install -m 644 template/wizard/uninstall "$st/wizard/uninstall"

  install -m 644 src/server.py        "$st/app/server.py"
  # 运行时须带上合并的职责模块。
  mkdir -p "$st/app/yuzip_server"
  install -m 644 src/yuzip_server/*.py "$st/app/yuzip_server/"
  install -m 644 src/app.js           "$st/app/www/app.js"
  install -m 644 src/index.html       "$st/app/www/index.html"
  install -m 644 src/style.css        "$st/app/www/style.css"
  install -m 644 "$TRIMJS"            "$st/app/www/vendor/trimjs.js"
  install -m 755 src/cmd-main         "$st/cmd/main"
  install -m 644 src/ui-config.json   "$st/app/ui/config"
  install -m 644 src/privilege.json   "$st/config/privilege"
  install -m 644 src/resource.json    "$st/config/resource"

  local cli="$DEPS/fnos-cli-$FNCLI_VER" cpu=x64
  [ "$platform" = arm ] && cpu=arm64
  install -m 755 "$cli/$cpu" "$st/app/bin/fnos-cli"
  install -m 644 "$cli/LICENSE" "$st/app/bin/fnos-cli-LICENSE"
  install -m 644 "$cli/THIRD_PARTY_NOTICES.txt" "$st/app/bin/fnos-cli-NOTICES.txt"
  install -m 755 "$sevenz/7zzs"             "$st/app/bin/7zzs"
  install -m 644 "$sevenz/License.txt"      "$st/app/bin/7z-License.txt"
  local aeslib=$AES_LIB_X64
  [ "$platform" = arm ] && aeslib=$AES_LIB_ARM64
  install -m 644 "$aeslib"                  "$st/app/bin/libyuzip_aes.so"

  # fnpack 只打包已知目录，安装后平铺到 $TRIM_APPDEST/runtime/。
  mkdir -p "$st/app/runtime"
  copy_tree "$pyruntime/bin" "$st/app/runtime/"
  copy_tree "$pyruntime/lib" "$st/app/runtime/"
  find "$st/app/runtime" -type f -exec chmod 644 {} +
  chmod 755 "$st/app/runtime/bin/python${PY_MINOR}"

  sed "s/^platform *=.*/platform              = $platform/" src/manifest > "$st/manifest"
  chmod 644 "$st/manifest"

  install -m 644 "$icondir/ICON.PNG"        "$st/ICON.PNG"
  install -m 644 "$icondir/ICON_256.PNG"    "$st/ICON_256.PNG"
  install -m 644 "$icondir/ICON.PNG"        "$st/app/ui/images/icon_64.png"
  install -m 644 "$icondir/ICON_256.PNG"    "$st/app/ui/images/icon_256.png"
  find "$st" -name '.DS_Store' -print0 | xargs -0 rm -f
}

case " $ARCHS " in *" x86 "*) make_stage x86 x86 "$SEVENZ_X64" "$PY_X64" ;; esac
case " $ARCHS " in *" arm "*) make_stage arm arm "$SEVENZ_ARM64" "$PY_ARM64" ;; esac

# fnpack 用已导入证书签名；只有输出明确为“未配置证书/无证书”才退回 --nosign。
# YUZIP_NOSIGN=1 强制未签名；YUZIP_REQUIRE_SIGN=1 禁止未配置证书时降级。
NO_CERT_RE='((developer )?certificate|private key)( file)? (is )?not (configured|found)|no certificate'
choose_sign_opt() {
  SIGN_OPT=""
  if [ "${YUZIP_NOSIGN:-0}" = "1" ]; then
    SIGN_OPT="--nosign"
    log "building UNSIGNED packages (YUZIP_NOSIGN set)"
    return
  fi
  local cert_status cert_rc
  if cert_status=$("$FNPACK" cert status 2>&1); then
    cert_rc=0
  else
    cert_rc=$?
  fi
  if [ "$cert_rc" -eq 0 ] && ! printf '%s' "$cert_status" | grep -Eiq "$NO_CERT_RE"; then
    log "building SIGNED packages with the imported developer certificate"
    return
  fi
  if printf '%s' "$cert_status" | grep -Eiq "$NO_CERT_RE"; then
    [ "${YUZIP_REQUIRE_SIGN:-}" = "1" ] \
      && die "未配置 fnpack 签名证书，且 YUZIP_REQUIRE_SIGN=1 禁止降级未签名：$cert_status"
    SIGN_OPT="--nosign"
    log "building UNSIGNED packages (no developer certificate)"
    return
  fi
  die "fnpack cert status 异常（非无证书错误，rc=${cert_rc}），拒绝静默降级：$cert_status"
}
choose_sign_opt

# 轻量整包自检：FPK 是 gzip tar，外层含 manifest 与 app.tgz；
# 校验结构完整、manifest 内嵌的 app.tgz MD5 与实际一致，防“能出包但内容是坏的”。
verify_fpk() {
  local fpk=$1
  "$PY" - "$fpk" <<'PY'
import tarfile, sys, io, hashlib, re
path = sys.argv[1]
PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
try:
    with tarfile.open(path, "r:gz") as outer:
        names = outer.getnames()
        for req in ("manifest", "app.tgz", "ICON.PNG"):
            if req not in names:
                print(f"FPK lacks {req}: {path}", file=sys.stderr)
                sys.exit(1)
        for icon in ("ICON.PNG", "ICON_256.PNG"):
            if icon not in names:
                continue
            f = outer.extractfile(icon)
            head = f.read(8) if f is not None else b""
            if head != PNG_MAGIC:
                print(f"FPK {icon} is not a real PNG (bad magic): {path}", file=sys.stderr)
                sys.exit(1)
        cmd_files = [m for m in outer.getmembers() if m.name.startswith("cmd/") and m.isfile()]
        if not any(m.name == "cmd/main" for m in cmd_files):
            print(f"FPK lacks regular cmd/main: {path}", file=sys.stderr)
            sys.exit(1)
        for m in cmd_files:
            if not (m.mode & 0o111) or (m.mode & 0o002):
                print(f"FPK {m.name} bad mode {oct(m.mode)} (need exec, no world-write): {path}", file=sys.stderr)
                sys.exit(1)
        manifest = outer.extractfile("manifest").read().decode("utf-8", "replace")
        app_tgz = outer.extractfile("app.tgz")
        if app_tgz is None:
            print(f"FPK app.tgz is not a regular file: {path}", file=sys.stderr)
            sys.exit(1)
        app_tgz_bytes = app_tgz.read()
        got = hashlib.md5(app_tgz_bytes).hexdigest()
        matched = re.search(r"(?m)^\s*checksum\s*=\s*([0-9a-fA-F]{32})\s*$", manifest)
        if not matched or matched.group(1).lower() != got:
            print(f"app.tgz md5 {got} does not match manifest checksum of {path}", file=sys.stderr)
            sys.exit(1)
        with tarfile.open(fileobj=io.BytesIO(app_tgz_bytes), mode="r:gz") as inner:
            for req in ("bin/7zzs", "bin/fnos-cli"):
                try:
                    info = inner.getmember(req)
                except KeyError:
                    print(f"app.tgz lacks {req}: {path}", file=sys.stderr)
                    sys.exit(1)
                if not info.isfile() or not (info.mode & 0o111):
                    print(f"app.tgz {req} missing exec bit: {path}", file=sys.stderr)
                    sys.exit(1)
except (tarfile.TarError, OSError, EOFError) as exc:
    print(f"bad FPK {path}: {exc}", file=sys.stderr)
    sys.exit(1)
print(f"FPK integrity ok: {path}")
PY
}

build_one() {
  local st=$1 arch=$2 f out=""
  local st_dir="$ROOT/$st"
  # fnpack 不支持 -o 输出目录，固定写到当前目录；每次在独立空临时目录里执行，产物唯一。
  FPK_TMPDIR=$(mktemp -d "$DEPS/fpk-out.XXXXXX")
  ( cd "$FPK_TMPDIR" && "$FNPACK" build -d "$st_dir" $SIGN_OPT >/dev/null )
  for f in "$FPK_TMPDIR"/*.fpk; do
    [ -f "$f" ] || continue
    if [ -n "$out" ]; then die "fnpack produced multiple packages for $arch in $FPK_TMPDIR"; fi
    out=$f
  done
  [ -n "$out" ] && [ -s "$out" ] || die "fnpack produced no package for $arch"
  verify_fpk "$out"
  mv "$out" "dist/com.yu.yuzip-${VERSION}-${arch}.fpk"
  rm -rf "$FPK_TMPDIR"
  FPK_TMPDIR=""
  log "built dist/com.yu.yuzip-${VERSION}-${arch}.fpk"
}

case " $ARCHS " in *" x86 "*) build_one stage-x86 x86 ;; esac
case " $ARCHS " in *" arm "*) build_one stage-arm arm ;; esac

# 可选完整冒烟：与 CI 同源的 smoke_fpk.py 会解包并真实启动服务（仅 Linux 支持），
# 且要求未签名 x86 包；比上面的轻量自检严得多。
if [ "${YUZIP_SMOKE:-0}" = "1" ]; then
  case $(uname -s) in
    Linux)
      if [ "$SIGN_OPT" != "--nosign" ]; then
        die "YUZIP_SMOKE=1 requires UNSIGNED packages, but SIGN_OPT='$SIGN_OPT' (set YUZIP_NOSIGN=1 to disable signing)"
      fi
      log "running full FPK smoke via tools/smoke_fpk.py"
      "$PY" "$ROOT/tools/smoke_fpk.py" "$ROOT/dist/com.yu.yuzip-${VERSION}-x86.fpk"
      ;;
    *)
      log "YUZIP_SMOKE=1 ignored: full smoke (smoke_fpk.py) needs Linux, current is $(uname -s)"
      ;;
  esac
fi

echo
# 只列出本次构建的产物，避免混入另一架构的旧包。
for a in $ARCHS; do
  ls -lh "dist/com.yu.yuzip-${VERSION}-${a}.fpk"
done
for f in dist/com.yu.yuzip-*.fpk; do
  [ -f "$f" ] || continue
  built=0
  for a in $ARCHS; do
    if [ "$f" = "dist/com.yu.yuzip-${VERSION}-${a}.fpk" ]; then built=1; break; fi
  done
  if [ "$built" = "0" ]; then
    log "note: other-arch packages in dist/ may be from earlier builds (e.g. $f); not listed above"
    break
  fi
done
