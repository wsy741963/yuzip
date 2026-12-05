#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""yuzip backend — runs as a Unix-socket HTTP service behind the fnOS unified gateway.

Only Python 3 standard library is used.  Compression is delegated to the bundled
static 7-Zip binary (7zzs); ZIP files with legacy (non-UTF-8) filenames are
extracted/repaired with Python's zipfile so garbled names can be fixed by
choosing a code page.
"""

import html
import json
import os
import re
import shutil
import socket
import socketserver
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
import uuid
import zipfile
from http.server import BaseHTTPRequestHandler

APP_NAME = "yuzip"
APPDEST = os.environ.get("TRIM_APPDEST", os.path.dirname(os.path.abspath(__file__)))
WWW_DIR = os.environ.get("YUZIP_WWW", os.path.join(APPDEST, "www"))
SEVENZ = os.environ.get("YUZIP_7Z", os.path.join(APPDEST, "bin", "7zzs"))
GATEWAY_PREFIX = os.environ.get("GATEWAY_PREFIX", "/app/yuzip").rstrip("/")
SOCKET_PATH = os.environ.get("SOCKET_PATH", os.path.join(APPDEST, "app.sock"))
API_SOCKET = "/var/run/trim_open_gateway_apiscope.socket"

VOL_RE = re.compile(r"^/vol\d+(/|$)")
VOL_ROOT_RE = re.compile(r"^/vol\d+$")
JOBS = {}
JOBS_LOCK = threading.Lock()

MAX_BODY = 2 * 1024 * 1024
JOB_KEEP_SECONDS = 3600
JOB_MAX = 200

# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------

def log(msg):
    # Command lines can carry raw filename bytes (surrogate escapes), which
    # cannot be encoded to UTF-8. Park them in the private use area so logging
    # a tricky filename never takes the request down with it.
    try:
        msg = "%s" % msg
    except Exception:
        pass
    print("[yuzip] %s %s" % (time.strftime("%Y-%m-%d %H:%M:%S"), json_safe(msg)), flush=True)


def json_safe(obj):
    """Make a response encodable: lone surrogates cannot be written as UTF-8.

    Listing names may legitimately contain undecodable filename bytes, which
    arrive as surrogate escapes; they are parked in the private use area (the
    same convention 7-Zip uses) so the JSON stays valid and the front end can
    still hand the exact name back to us.
    """
    if isinstance(obj, str):
        return pua_escape(obj)
    if isinstance(obj, dict):
        return {json_safe(k): json_safe(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [json_safe(v) for v in obj]
    return obj


def json_response(handler, code, obj):
    body = json.dumps(json_safe(obj), ensure_ascii=False).encode("utf-8")
    handler.send_response(code)
    handler.send_header("Content-Type", "application/json; charset=utf-8")
    handler.send_header("Content-Length", str(len(body)))
    handler.send_header("Cache-Control", "no-store")
    handler.end_headers()
    handler.wfile.write(body)


def error(handler, code, message, **extra):
    payload = {"ok": False, "error": message}
    payload.update(extra)
    json_response(handler, code, payload)


class PasswordRequired(Exception):
    """Raised when an archive's contents are unreadable without a password.

    Carries a flag so the front end can turn this into a password prompt
    instead of a plain red error line.
    """

    def __init__(self, message, encrypted=True):
        super(PasswordRequired, self).__init__(message)
        self.encrypted = encrypted


def read_json(handler):
    try:
        length = int(handler.headers.get("Content-Length", "0"))
    except ValueError:
        raise ValueError("invalid Content-Length")
    if length <= 0 or length > MAX_BODY:
        raise ValueError("request body too large")
    raw = handler.rfile.read(length)
    data = json.loads(raw.decode("utf-8"))
    if not isinstance(data, dict):
        raise ValueError("JSON object expected")
    return data


def safe_path(path, must_exist=False):
    """Validate a /volN/... path supplied by the user (front end)."""
    if not isinstance(path, str) or not path.strip():
        raise ValueError("路径不能为空")
    path = path.strip()
    if not path.startswith("/"):
        raise ValueError("路径必须是 /volN/... 开头的绝对路径")
    norm = os.path.normpath(path)
    if not VOL_RE.match(norm) or VOL_ROOT_RE.match(norm):
        raise ValueError("只允许访问 /volN/ 存储路径（不能直接使用卷根目录）")
    real = os.path.realpath(norm)
    if not VOL_RE.match(real) or VOL_ROOT_RE.match(real):
        raise ValueError("路径指向存储区域之外")
    if must_exist and not os.path.exists(real):
        raise ValueError("路径不存在: %s" % path)
    # Return the resolved path: it is what we actually read/write, so the
    # containment check and the following file operation apply to the same name.
    return real


def browse_dirs(path, uid):
    """List sub-directories under a /volN/... path for the in-app folder picker.

    Unlike safe_path this allows the volume root itself (/volN) and the user
    home root (/volN/1000), which are valid *browse* starting points even though
    they cannot be used as an archive source/output file. Only directories the
    current gateway user may read are returned.
    """
    if not path:
        # Default starting point: the first volume that has a uid home folder.
        for vol in range(1, 10):
            guess = "/vol%d/%d" % (vol, int(uid)) if str(uid).isdigit() else "/vol%d/1000" % vol
            if os.path.isdir(guess):
                path = guess
                break
        if not path:
            raise ValueError("找不到可浏览的目录")
    path = os.path.normpath(path.strip())
    if not VOL_RE.match(path) and not VOL_ROOT_RE.match(path):
        raise ValueError("只能浏览 /volN/ 下的目录")
    real = os.path.realpath(path)
    if not VOL_RE.match(real) and not VOL_ROOT_RE.match(real):
        raise ValueError("路径指向存储区域之外")
    if not os.path.isdir(real):
        raise ValueError("不是目录: %s" % path)
    entries = []
    try:
        names = sorted(os.listdir(real))
    except OSError as exc:
        raise ValueError("无法读取目录: %s" % exc)
    for name in names:
        if name.startswith("."):
            continue
        child = os.path.join(real, name)
        try:
            if not os.path.isdir(child):
                continue
        except OSError:
            continue
        if check_acl(child, uid, "read") is False:
            continue
        entries.append({"name": name, "path": child})
    return {"path": real, "entries": entries}


def safe_join(base, member):
    """Join an archive member into base, rejecting traversal / absolute paths."""
    member = member.replace("\\", "/").lstrip("/")
    parts = []
    for part in member.split("/"):
        if part in ("", ".", ".."):
            if part == "..":
                raise ValueError("压缩包包含非法路径: %s" % member)
            continue
        parts.append(part)
    target = os.path.normpath(os.path.join(base, *parts))
    base_real = os.path.realpath(base)
    target_real = os.path.realpath(target)
    if target_real != base_real and not target_real.startswith(base_real + os.sep):
        raise ValueError("压缩包包含越界路径: %s" % member)
    # Return the resolved target so the caller writes exactly the path that was
    # checked (a symlinked directory cannot redirect the write afterwards).
    return target_real


# 7-Zip signals filename bytes it cannot decode in two different ways:
#   * old builds (<= 24.x) mapped each byte to the private use area as U+EF00+byte
#   * current builds (26.x) pass the raw bytes through, so Python's filesystem
#     decoding turns them into surrogate escapes (U+DC80..U+DCFF)
# Both markers are reversible, so a listing name can always be turned back into
# the exact bytes the archive stores.
PUA_BASE = 0xEF00
SUR_BASE = 0xDC00


def has_raw_bytes(name):
    """True when the name carries undecodable filename bytes rather than text."""
    return any(0xEF00 <= ord(ch) <= 0xEFFF or 0xDC80 <= ord(ch) <= 0xDCFF
               for ch in name)


def pua_escape(name):
    """Park a raw-byte name in the private use area so it survives JSON.

    Lone surrogates cannot be encoded as UTF-8, and every response is JSON, so
    raw-byte names are normalised into U+EF00+byte on the way out.

    The whole name is converted, not just its surrogate characters. A byte pair
    inside a legacy-encoded name can happen to be valid UTF-8 on its own (GBK
    bytes C4 BC are also U+013C), in which case that character decodes normally
    and would be lost by a byte-wise restore that only rewrites surrogates.
    """
    if not any(0xDC80 <= ord(ch) <= 0xDCFF for ch in name):
        return name
    # ASCII stays readable (paths keep their separators), every other byte
    # becomes U+EF00+byte. Both forms convert back 1:1.
    return "".join(chr(b) if b < 0x80 else chr(PUA_BASE + b)
                   for b in name_to_bytes(name))


def name_to_bytes(name):
    """Turn a 7-Zip listing name back into the raw bytes stored in the archive."""
    if any(0xEF00 <= ord(ch) <= 0xEFFF for ch in name):
        # Placeholder form: one character per byte. Anything outside the private
        # use area is plain ASCII (see pua_escape), so it maps back directly.
        out = bytearray()
        for ch in name:
            code = ord(ch)
            if 0xEF00 <= code <= 0xEFFF:
                out.append(code - PUA_BASE)
            elif code < 0x80:
                out.append(code)
            else:
                out += ch.encode("utf-8", "surrogateescape")
        return bytes(out)
    if any(0xDC80 <= ord(ch) <= 0xDCFF for ch in name):
        return name.encode("utf-8", "surrogateescape")
    try:
        return name.encode("utf-8")
    except UnicodeEncodeError:
        return name.encode("cp437", "replace")


def fix_name(name, codec, from_bytes=False):
    """Re-decode an archive member name with the chosen legacy codec.

    `from_bytes` is used for anything listed by 7-Zip, where undecodable bytes
    arrive as private-use characters or surrogate escapes rather than as CP437
    text. Plain ZIP members still need the CP437 round trip.
    """
    if not codec or codec.lower() in ("utf-8", "utf8", "auto"):
        return pua_escape(name)
    try:
        if from_bytes:
            return name_to_bytes(name).decode(codec)
        return name.encode("cp437").decode(codec)
    except (UnicodeEncodeError, UnicodeDecodeError, LookupError):
        return pua_escape(name)


def looks_garbled(name):
    """True when a listed name is not plain text, i.e. the bytes were not UTF-8."""
    return has_raw_bytes(name) or any(0x2500 <= ord(ch) <= 0x259F for ch in name) or bool(
        re.search(r"[ÃÂÐÑÒÓÔÕÖØÙÚÛÜÝÞß][\x80-\xff]", name)
    )


CODEPAGES = ("gbk", "big5", "cp932", "cp949", "cp850", "cp437")


def score_decoded(text):
    """How much a decoded name looks like real filename text.

    Single-byte code pages can technically decode almost any byte sequence, so
    "it decoded" is not evidence. Counting CJK ideographs and penalising the
    fallout that wrong guesses produce (half-width katakana, C1 controls,
    unknown CJK ranges) reliably separates GBK from CP932 on the same bytes.
    """
    score = 0
    for ch in text:
        cp = ord(ch)
        if cp < 0x20 or 0x7F <= cp <= 0x9F:
            score -= 5
        elif 0xFF61 <= cp <= 0xFF9F:
            # Half-width katakana: what CP932 produces when it swallows GBK
            # bytes it has no business decoding.
            score -= 3
        elif 0x3040 <= cp <= 0x30FF:
            score += 1  # real kana
        elif 0x4E00 <= cp <= 0x9FFF or 0x3400 <= cp <= 0x4DBF:
            score += 3
        elif 0xAC00 <= cp <= 0xD7AF:
            score += 3
        elif cp >= 0xF900:
            score -= 2  # private use / compatibility fallout
    return score


# This app ships on fnOS Mainland, where nearly every legacy archive comes from
# a Chinese Windows box. Ties therefore go to GBK/Big5 rather than to a code
# page that merely decodes the same bytes into rarer characters.
CODEPAGE_PRIOR = {"gbk": 2, "big5": 1}


def pick_codepage(names):
    """Choose the legacy code page that best explains these raw-byte names."""
    if not names:
        return ""
    best, best_score = "", 0
    for codec in CODEPAGES:
        score = CODEPAGE_PRIOR.get(codec, 0)
        for name in names:
            try:
                decoded = name_to_bytes(name).decode(codec)
            except (UnicodeDecodeError, LookupError):
                continue
            score += score_decoded(decoded)
        if score > best_score:
            best, best_score = codec, score
    return best


def guess_codepage(entries):
    """Pick the legacy code page for a listing that has undecodable names."""
    return pick_codepage([e.get("Path", "") for e in entries if has_raw_bytes(e.get("Path", ""))])


def codepage_choices():
    return [
        {"value": "", "label": "自动 / UTF-8（默认）"},
        {"value": "gbk", "label": "GBK / CP936（简体中文）"},
        {"value": "big5", "label": "Big5 / CP950（繁体中文）"},
        {"value": "cp932", "label": "Shift-JIS / CP932（日文）"},
        {"value": "cp949", "label": "EUC-KR / CP949（韩文）"},
        {"value": "cp437", "label": "CP437（DOS 西欧）"},
        {"value": "cp850", "label": "CP850（DOS 拉丁）"},
    ]


def check_acl(path, uid, mode="read"):
    """Call trim.file.checkUserACL for the current gateway user.

    Returns True (allowed), False (denied) or None (check unavailable — local dev).
    """
    token = os.environ.get("TRIM_API_TOKEN", "")
    if not token:
        # No token at all means we are not running behind the fnOS gateway
        # (local development). Nothing to check against, so allow.
        return None
    if not uid:
        # Inside fnOS the gateway always injects the user id; a missing id means
        # the request did not come through the gateway, so refuse.
        log("ACL check: missing X-Trim-Userid, denying")
        return False
    payload = {
        "reqId": str(int(time.time() * 1000)),
        "req": "trim.file.checkUserACL",
        "appName": APP_NAME,
        "data": {"uid": int(uid), "path": path},
    }
    body = json.dumps(payload).encode("utf-8")
    req = (
        "POST /api/v1/trimapp HTTP/1.1\r\n"
        "Host: localhost\r\n"
        "Content-Type: application/json\r\n"
        "Authorization: Bearer %s\r\n"
        "Content-Length: %d\r\n"
        "Connection: close\r\n\r\n" % (token, len(body))
    ).encode("utf-8") + body
    try:
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(5)
        s.connect(API_SOCKET)
        s.sendall(req)
        chunks = []
        while True:
            chunk = s.recv(65536)
            if not chunk:
                break
            chunks.append(chunk)
        s.close()
        raw = b"".join(chunks)
        payload = raw.split(b"\r\n\r\n", 1)[-1]
        result = json.loads(payload.decode("utf-8", "replace"))
        if result.get("code") != 0:
            log("ACL check failed: %s" % result.get("msg"))
            return False
        data = result.get("data") or {}
        if isinstance(data, list) and data:
            data = data[0]
        if not isinstance(data, dict):
            log("ACL check: unexpected response shape, denying")
            return False
        key = {"read": "readable", "write": "writable", "delete": "deletable"}.get(mode, "readable")
        return bool(data.get(key, False))
    except Exception as exc:
        # Fail closed when a token is present: an unreachable ACL service must
        # never turn into "everyone may read/write every file".
        log("ACL check failed (%s), denying" % exc)
        return False


def mask_secrets(argv):
    """Hide -p<password> values before a command line is logged."""
    out = []
    for arg in argv:
        if isinstance(arg, bytes):
            text = arg.decode("utf-8", "surrogateescape")
            out.append("-p***" if text.startswith("-p") and len(text) > 2 else text)
        elif arg.startswith("-p") and len(arg) > 2:
            out.append("-p***")
        else:
            out.append(arg)
    return " ".join(out)


# ---------------------------------------------------------------------------
# password vault
# ---------------------------------------------------------------------------
# Saved extraction passwords, so a repeated archive does not have to be typed
# again. Stored per gateway user, 0600, never echoed back to the browser in
# clear text.

VAULT_FILE = os.environ.get("YUZIP_VAULT", os.path.join(
    os.environ.get("TRIM_PKGVAR") or os.environ.get("TRIM_APPDATA") or APPDEST,
    "passwords.json"))
VAULT_LOCK = threading.Lock()
VAULT_MAX = 200


def _vault_load():
    try:
        with open(VAULT_FILE, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _vault_save(data):
    directory = os.path.dirname(VAULT_FILE)
    if directory:
        os.makedirs(directory, exist_ok=True)
    tmp = VAULT_FILE + ".tmp"
    # Create with 0600 from the start: the file holds plain passwords.
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False, indent=2)
    os.replace(tmp, VAULT_FILE)
    try:
        os.chmod(VAULT_FILE, 0o600)
    except OSError:
        pass


def _vault_key(uid):
    return str(uid or 0)


def vault_list(uid):
    """Saved password entries for one user (passwords included: the user owns them)."""
    with VAULT_LOCK:
        items = _vault_load().get(_vault_key(uid)) or []
    return [it for it in items if isinstance(it, dict) and it.get("password")]


def vault_remember(uid, password, label="", path=""):
    """Store a password once; updating the label/path when it already exists."""
    password = (password or "").strip()
    if not password:
        return False
    with VAULT_LOCK:
        data = _vault_load()
        key = _vault_key(uid)
        items = data.get(key) or []
        entry = None
        for it in items:
            if isinstance(it, dict) and it.get("password") == password:
                entry = it
                break
        if entry is None:
            entry = {"id": uuid.uuid4().hex[:10], "password": password,
                     "label": (label or "未命名").strip(), "path": path or "",
                     "created": int(time.time())}
            items.append(entry)
        else:
            if label:
                entry["label"] = label.strip()
            if path:
                entry["path"] = path
        data[key] = items[-VAULT_MAX:]
        _vault_save(data)
    return True


def vault_forget(uid, entry_id):
    with VAULT_LOCK:
        data = _vault_load()
        key = _vault_key(uid)
        items = [it for it in (data.get(key) or [])
                 if not (isinstance(it, dict) and it.get("id") == entry_id)]
        data[key] = items
        _vault_save(data)
    return True


def vault_unlock(uid, path):
    """Try every saved password against an archive until one lists it.

    Returns the working password or "" — this is what makes "already configured
    passwords can be picked directly" work without asking the user again.
    """
    if not path:
        return ""
    items = vault_list(uid)
    if not items:
        return ""
    # Entries tied to this exact path first, then everything else.
    items.sort(key=lambda it: 0 if it.get("path") == path else 1)
    for it in items:
        pwd = it.get("password") or ""
        try:
            if _password_opens(path, pwd):
                return pwd
        except Exception:
            continue
    return ""


def _password_opens(path, password):
    """Cheap probe: does this password let 7-Zip read the archive at all?"""
    try:
        wrapper = tar_wrapper(path)
        if wrapper:
            return False
        rc, out = run7z(["t", "-p%s" % password, "-bso0", "-bsp0", "--", path], timeout=25)
        lowered = (out or "").lower()
        if "wrong password" in lowered or "enter password" in lowered:
            return False
        return rc == 0
    except Exception:
        return False


def run7z(args, job=None, timeout=None):
    # -y must come right after the command: a trailing -y would be parsed as a
    # filename when the caller used `--` to stop switch parsing.
    cmd = [SEVENZ, args[0], "-y"] + args[1:]
    log("run: %s" % mask_secrets(cmd))
    if job is None:
        proc = subprocess.run(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                              stderr=subprocess.STDOUT, text=True,
                              errors="surrogateescape", timeout=timeout)
        return proc.returncode, proc.stdout
    proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, text=True,
                            errors="surrogateescape", bufsize=1)
    job["proc"] = proc
    lines = []
    for line in proc.stdout:
        line = line.rstrip("\r\n")
        # Keep blank lines in the captured output: `l -slt` uses them as the
        # separator between member blocks, so dropping them merges every entry.
        lines.append(line)
        if line.strip():
            job["log"].append(line)
            del job["log"][:-300]
        m = re.search(r"(\d{1,3})%", line)
        if m:
            job["progress"] = int(m.group(1))
    proc.wait(timeout=timeout)
    job["proc"] = None
    job["procs"] = []
    if job.get("cancelled"):
        raise RuntimeError("任务已取消")
    return proc.returncode, "\n".join(lines)


def _dos_datetime(ts):
    t = time.localtime(ts)
    if t.tm_year < 1980:
        return 0, 0x21  # 1980-01-01 00:00:00
    ddate = ((t.tm_year - 1980) << 9) | (t.tm_mon << 5) | t.tm_mday
    dtime = (t.tm_hour << 11) | (t.tm_min << 5) | (t.tm_sec // 2)
    return dtime, ddate


def zip_archive_with_codec(job, sources, out, codec, level=6, volume=None):
    """Create a ZIP whose member names are the raw bytes of a legacy code page.

    Writes the local-file and central-directory headers directly so the name
    bytes stay GBK/Big5/... and bit 11 (the UTF-8 flag) is clear, which is what
    Windows Explorer and older tools expect. Data is streamed through zlib
    deflate (no whole-file buffering) and the header sizes are patched in place
    afterwards, so the result is an ordinary portable ZIP.
    """
    import struct
    import zlib

    try:
        "测试".encode(codec)
    except (UnicodeEncodeError, LookupError):
        raise ValueError("无效的文件名编码: %s" % codec)
    if volume and volume not in ("0", "0b", "0k", "0m", "0g"):
        raise ValueError("传统编码 ZIP 不支持分卷；如需分卷请选择 UTF-8 或 7z 格式")

    entries = []
    for src in sources:
        if os.path.isdir(src):
            base = os.path.basename(os.path.normpath(src))
            for root, dirs, files in os.walk(src):
                dirs.sort()
                rel_root = os.path.relpath(root, src).replace(os.sep, "/")
                if rel_root == ".":
                    rel_root = ""
                # Directory records keep empty folders alive; a trailing slash
                # is what ZIP consumers look for.
                arc_dir = (base + ("/" + rel_root if rel_root else "") + "/") if base else (rel_root + "/" if rel_root else "")
                if arc_dir:
                    entries.append((root, arc_dir, True))
                for name in sorted(files):
                    full = os.path.join(root, name)
                    rel = os.path.relpath(full, src).replace(os.sep, "/")
                    entries.append((full, (base + "/" + rel) if base else rel, False))
        else:
            entries.append((src, os.path.basename(src), False))
    if not entries:
        raise ValueError("没有可压缩的文件")
    # The classic ZIP footer stores sizes/offsets in 32 bits and the entry
    # count in 16 bits. ZIP64 records are not written here, so refuse the
    # out-of-range cases instead of producing a corrupt archive.
    if len(entries) > 65535:
        raise ValueError("文件数量超过 65535 个，GBK 编码的 ZIP 无法记录；请改用 UTF-8 编码或 7z 格式")
    total_bytes = 0
    for full, _arc, is_dir in entries:
        if is_dir:
            continue
        try:
            total_bytes += os.path.getsize(full)
        except OSError:
            pass
        if total_bytes > 0xFFFFFFFE:
            raise ValueError("总大小超过 4 GB，GBK 编码的 ZIP 无法记录；请改用 UTF-8 编码或 7z 格式")
    total = max(1, len(entries))
    level = max(1, min(9, int(level or 6)))

    parent = os.path.dirname(out)
    if parent:
        os.makedirs(parent, exist_ok=True)

    try:
        _write_zip(fh_path=out, entries=entries, codec=codec, level=level, job=job,
                   total=total)
    except Exception:
        # Do not leave a truncated archive behind after a failure or cancel.
        try:
            os.unlink(out)
        except OSError:
            pass
        raise
    return {"output": out, "format": "zip", "filenameEncoding": codec,
            "method": "raw-zip-headers(deflate)", "count": len(entries)}


def _write_zip(fh_path, entries, codec, level, job, total):
    import struct
    import zlib

    with open(fh_path, "wb") as fh:
        central = []
        for i, (full, arc, is_dir) in enumerate(entries):
            if job.get("cancelled"):
                raise RuntimeError("任务已取消")
            try:
                name = arc.encode(codec)
            except UnicodeEncodeError:
                raise ValueError("文件名「%s」含有 %s 无法表示的字符（如 emoji），请改用 UTF-8 编码" % (arc, codec))
            st = os.stat(full)
            if is_dir:
                dtime, ddate = _dos_datetime(st.st_mtime)
                offset = fh.tell()
                fh.write(struct.pack("<4s5H3L2H", b"PK\x03\x04", 20, 0, 0, dtime, ddate,
                                     0, 0, 0, len(name), 0) + name)
                central.append((name, 0, 0, 0, offset, dtime, ddate, True))
                job["progress"] = int((i + 1) * 100 / total)
                continue
            dtime, ddate = _dos_datetime(st.st_mtime)
            offset = fh.tell()
            # local file header: deflate, no UTF-8 flag, placeholders patched below
            fh.write(struct.pack("<4s5H3L2H", b"PK\x03\x04", 20, 0, 8, dtime, ddate,
                                 0, 0, 0, len(name), 0) + name)
            co = zlib.compressobj(level, zlib.DEFLATED, -15)
            crc = 0
            csize = 0
            usize = 0
            with open(full, "rb") as sf:
                while True:
                    chunk = sf.read(1024 * 1024)
                    if not chunk:
                        break
                    if job.get("cancelled"):
                        raise RuntimeError("任务已取消")
                    usize += len(chunk)
                    crc = zlib.crc32(chunk, crc)
                    data = co.compress(chunk)
                    if data:
                        fh.write(data)
                        csize += len(data)
            tail = co.flush()
            fh.write(tail)
            csize += len(tail)
            crc &= 0xFFFFFFFF
            end = fh.tell()
            # patch crc/csize/usize into the local header (offsets 14/18/22)
            fh.seek(offset + 14)
            fh.write(struct.pack("<3L", crc, csize, usize))
            fh.seek(end)
            central.append((name, crc, csize, usize, offset, dtime, ddate, False))
            job["progress"] = int((i + 1) * 100 / total)
            job["log"].append(arc)
            del job["log"][:-300]

        cd_start = fh.tell()
        for name, crc, csize, usize, offset, dtime, ddate, is_dir in central:
            # Directories are stored (method 0); files were deflated above.
            method = 0 if is_dir else 8
            # "Made by" = UNIX (3) so external_attr carries real mode bits: this
            # is what lets Linux consumers see executable bits and folders.
            made_by = (3 << 8) | 20
            ext_attr = ((0o40755 if is_dir else 0o100644) & 0xFFFF) << 16
            fh.write(struct.pack("<4s6H3L5H2L", b"PK\x01\x02", made_by, 20, 0, method,
                                 dtime, ddate, crc, csize, usize, len(name), 0, 0, 0, 0,
                                 ext_attr, offset) + name)
        cd_size = fh.tell() - cd_start
        fh.write(struct.pack("<4s4H2LH", b"PK\x05\x06", 0, 0, len(central), len(central),
                             cd_size, cd_start, 0))


def is_zip(path):
    return os.path.splitext(path)[1].lower() in (
        ".zip", ".jar", ".apk", ".docx", ".xlsx", ".pptx", ".odt", ".ods", ".odp", ".epub", ".whl"
    )


TAR_SUFFIXES = (".tar.gz", ".tar.bz2", ".tar.xz", ".tar.zst", ".tgz", ".tbz2", ".txz")
TAR_STREAMS = {"gz": "gzip", "bz2": "bzip2", "xz": "xz", "zst": "zstd", "zstd": "zstd"}


def tar_wrapper(path):
    """Return the inner compressor name when path is a single-stream *.tar.* file.

    7-Zip treats foo.tar.gz as a gzip archive holding ONE member named foo.tar,
    so listing yields a single entry and `x -- member` filters nothing. Such
    files must be expanded twice: gzip-in -> tar listing/extraction.
    """
    lower = path.lower()
    if not lower.endswith(TAR_SUFFIXES):
        return None
    if lower.endswith((".tgz",)):
        return "gzip"
    if lower.endswith((".tbz2",)):
        return "bzip2"
    if lower.endswith((".txz",)):
        return "xz"
    tail = lower.rsplit(".", 1)[-1]
    return TAR_STREAMS.get(tail)


def parse_7z_listing(out):
    """Parse `7zz l -slt` output into member entries.

    The listing starts with a header block (archive path, Type, Physical Size)
    followed by a "----------" separator; only blocks after that separator are
    members, and blocks are separated by blank lines rather than dashes.
    """
    entries, cur, started = [], {}, False
    for line in out.splitlines():
        stripped = line.strip()
        if stripped.startswith("----------"):
            started = True
            cur = {}
            continue
        if not started:
            continue
        if not stripped:
            if cur.get("Path"):
                entries.append(cur)
            cur = {}
            continue
        if "=" in line:
            k, v = line.split("=", 1)
            cur[k.strip()] = v.strip()
    if cur.get("Path"):
        entries.append(cur)
    return entries


# ---------------------------------------------------------------------------
# job management
# ---------------------------------------------------------------------------

def sweep_jobs():
    """Drop old finished jobs so a long-running service does not grow forever."""
    now = time.time()
    with JOBS_LOCK:
        dead = [jid for jid, j in JOBS.items()
                if j.get("done") and now - j.get("finished", now) > JOB_KEEP_SECONDS]
        for jid in dead:
            JOBS.pop(jid, None)
        if len(JOBS) > JOB_MAX:
            finished = sorted((j.get("finished", 0), jid) for jid, j in JOBS.items() if j.get("done"))
            for _, jid in finished[:len(JOBS) - JOB_MAX]:
                JOBS.pop(jid, None)


def new_job(kind, title=""):
    jid = uuid.uuid4().hex[:12]
    with JOBS_LOCK:
        JOBS[jid] = {
            "id": jid, "kind": kind, "title": title or kind, "done": False, "ok": False,
            "progress": 0, "log": [], "error": None, "result": None,
            "proc": None, "procs": [], "cancelled": False,
            "started": time.time(), "finished": None,
        }
    sweep_jobs()
    return jid


def job_view(jid):
    with JOBS_LOCK:
        job = JOBS.get(jid)
        if not job:
            return None
        return {
            "id": job["id"], "kind": job["kind"], "title": job.get("title", job["kind"]),
            "done": job["done"], "ok": job["ok"], "progress": job["progress"],
            "log": job["log"][-60:], "error": job["error"], "result": job["result"],
            "cancelled": job.get("cancelled", False),
            "started": job.get("started", 0),
            "elapsed": round((job.get("finished") or time.time()) - job.get("started", 0), 1),
            # Set when the archive needs a password: the UI then prompts
            # instead of showing a bare error.
            "needPassword": job.get("needPassword", False),
        }


def list_jobs():
    """Snapshot of all retained jobs, newest first, for the monitor panel."""
    with JOBS_LOCK:
        ids = list(JOBS)
    views = [job_view(jid) for jid in ids]
    views = [v for v in views if v]
    views.sort(key=lambda v: v.get("started", 0), reverse=True)
    return views


def worker(jid, fn, params):
    job = JOBS[jid]
    try:
        result = fn(job, params)
        job["result"] = result
        job["ok"] = True
        job["progress"] = 100
    except PasswordRequired as exc:
        job["error"] = str(exc)
        job["needPassword"] = True
        log("job %s needs password" % jid)
    except Exception as exc:
        if job.get("cancelled"):
            job["error"] = "任务已取消"
        else:
            job["error"] = "%s: %s" % (type(exc).__name__, exc)
        log("job %s failed: %s" % (jid, job["error"]))
    finally:
        job["done"] = True
        job["finished"] = time.time()
        job["proc"] = None
        job["procs"] = []


# ---------------------------------------------------------------------------
# operations
# ---------------------------------------------------------------------------

def detect_mislabeled(path):
    """Return a helpful message when a file's extension lies about its format.

    A very common support case is a video/media file renamed to .zip (or .7z).
    7-Zip reports a generic "Is not archive"; sniffs the real magic bytes here
    so the UI can tell the user what the file actually is.
    """
    ext = os.path.splitext(path)[1].lower().lstrip(".")
    archive_exts = {
        "zip", "7z", "rar", "rar5", "tar", "gz", "tgz", "bz2", "tbz2", "tbz",
        "xz", "txz", "zst", "tzst", "lzma", "lz", "arj", "cab", "iso", "wim",
        "ar", "deb", "rpm", "cpio", "jar", "apk", "xpi", "whl", "epub",
    }
    if ext not in archive_exts:
        return ""
    try:
        with open(path, "rb") as f:
            head = f.read(16)
    except Exception:
        return ""
    # ftyp at offset 4 = ISO BMFF (MP4/M4V/MOV/HEIC). Not a ZIP archive.
    if len(head) >= 12 and head[4:8] == b"ftyp":
        brand = head[8:12].decode("ascii", "replace").strip()
        label = {"isom": "MP4 视频", "mp41": "MP4 视频", "mp42": "MP4 视频",
                 "qt  ": "MOV 视频", "heic": "HEIC 图片"}.get(brand, "视频/媒体文件")
        return "这个文件其实是 %s（扩展名是 .%s，但内容是 %s 格式），不是压缩包，无法解压。" % (
            label, ext, brand or "MP4")
    # Other obvious magic bytes that are definitely not archives.
    magic_labels = [
        (b"\x89PNG\r\n\x1a\n", "PNG 图片"),
        (b"\xff\xd8\xff", "JPEG 图片"),
        (b"%PDF", "PDF 文档"),
        (b"PK\x03\x04", ""),  # real ZIP — not a mismatch
        (b"7z\xbc\xaf'\x1c", ""),  # real 7z
        (b"Rar!\x1a\x07", ""),  # real RAR
    ]
    for sig, label in magic_labels:
        if head.startswith(sig) and label:
            return "这个文件其实是 %s（扩展名是 .%s），不是压缩包，无法解压。" % (label, ext)
    return ""


def do_list(job, params):
    path = safe_path(params.get("path"), must_exist=True)
    uid = params.get("uid")
    allowed = check_acl(path, uid)
    if allowed is False:
        raise ValueError("当前用户没有读取该文件的权限")
    mismatch = detect_mislabeled(path)
    if mismatch:
        raise ValueError(mismatch)
    codec = params.get("codepage") or ""
    lpassword = params.get("password") or ""
    auto_unlocked = False
    if not lpassword and params.get("useVault", True):
        # No password typed yet: reuse one the user already saved for this
        # archive instead of prompting again.
        saved = vault_unlock(uid, path)
        if saved:
            lpassword, auto_unlocked = saved, True
    largs = ["l", "-slt"]
    if lpassword:
        largs.append("-p%s" % lpassword)
    wrapper = tar_wrapper(path)
    if wrapper:
        out = list_tar_stream(job, path)
        rc = 0
    else:
        largs += ["--", path]
        rc, out = run7z(largs, job=job)
    lowered = (out or "").lower()
    if "enter password" in lowered or "wrong password" in lowered:
        if auto_unlocked:
            # The saved password no longer fits: fall through to asking.
            raise PasswordRequired("保存的密码打不开这个压缩包，请输入密码")
        raise PasswordRequired("该压缩包已加密（含文件名），需要密码才能列出内容")
    if rc != 0 and not parse_7z_listing(out):
        raise RuntimeError("7-Zip 无法读取压缩包（可能需要密码或分卷不完整）")
    entries = parse_7z_listing(out)
    # Names that 7-Zip could not decode (7z/rar/tar hold raw non-UTF-8 bytes just
    # like ZIP does) are offered back as text via the chosen code page.
    guessed = ""
    if not codec and any(looks_garbled(e.get("Path", "")) for e in entries):
        guessed = guess_codepage(entries)
    effective = codec or guessed
    for e in entries:
        original = e.get("Path", "")
        if effective and looks_garbled(original):
            e["FixedPath"] = fix_name(original, effective, from_bytes=True)
        else:
            e["FixedPath"] = original
        e["Garbled"] = looks_garbled(original)
    return {
        "path": path, "entries": entries, "count": len(entries),
        "zip": is_zip(path), "codepage": effective,
        "guessedCodepage": guessed,
        "suggestCodepage": bool(guessed),
        "output": out[-4000:],
        # Tell the front end a vault password was used so it can show a hint
        # and offer the value in the dropdown.
        "autoUnlocked": auto_unlocked,
        "usedPassword": lpassword if auto_unlocked else "",
    }


def extract_zip_with_codec(job, path, dest, codec, members=None, overwrite=True):
    """Extract a legacy-encoded ZIP with Python, repairing member names."""
    os.makedirs(dest, exist_ok=True)
    wanted = None
    if members:
        # The UI may send the raw 7-Zip name (private-use characters) or the
        # repaired one; accept either so a selection made before switching the
        # code page still matches.
        wanted = set()
        for m in members:
            wanted.add(m)
            wanted.add(fix_name(m, codec, from_bytes=True))
    count = 0
    skipped = 0
    with zipfile.ZipFile(path) as zf:
        infos = zf.infolist()
        total = len(infos) or 1
        for idx, zi in enumerate(infos):
            if job.get("cancelled"):
                raise RuntimeError("任务已取消")
            name = fix_name(zi.filename, codec)
            if wanted is not None:
                if zi.filename not in wanted and name not in wanted:
                    continue
            target = safe_join(dest, name)
            if zi.is_dir():
                os.makedirs(target, exist_ok=True)
            else:
                os.makedirs(os.path.dirname(target), exist_ok=True)
                if not overwrite and os.path.exists(target):
                    skipped += 1
                    job["log"].append("跳过已存在 %s" % name)
                    del job["log"][:-300]
                    continue
                with zf.open(zi) as src, open(target, "wb") as dst:
                    shutil.copyfileobj(src, dst, 1024 * 1024)
            count += 1
            job["progress"] = min(99, int(idx * 100 / total))
            job["log"].append("解出 %s" % name)
            del job["log"][:-300]
    return count, skipped


def zip_needs_codepage(path, password=""):
    """True when a ZIP's names cannot be decoded as UTF-8.

    7-Zip writes such names out as mojibake, so detecting it up front lets us
    take the repairing path instead of leaving a folder of broken names.
    """
    if password or not is_zip(path):
        return False
    try:
        with zipfile.ZipFile(path) as zf:
            for zi in zf.infolist():
                if zi.flag_bits & 0x800:
                    continue
                try:
                    zi.filename.encode("cp437").decode("utf-8")
                except (UnicodeEncodeError, UnicodeDecodeError):
                    return True
    except Exception:
        return False
    return False


def list_tar_stream(job, path):
    """List members of foo.tar.gz by expanding the outer stream into a tar."""
    p1 = subprocess.Popen([SEVENZ, "x", "-y", "-so", path], stdin=subprocess.DEVNULL,
                          stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    p2 = subprocess.Popen([SEVENZ, "l", "-slt", "-ttar", "-si"], stdin=p1.stdout,
                          stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                          text=True, errors="surrogateescape")
    p1.stdout.close()
    job["procs"] = [p1, p2]
    job["proc"] = p2
    lines = []
    for line in p2.stdout:
        line = line.rstrip("\r\n")
        lines.append(line)
        if line.strip():
            job["log"].append(line)
            del job["log"][:-300]
    p2.wait()
    p1.wait()
    job["proc"] = None
    if job.get("cancelled"):
        raise RuntimeError("任务已取消")
    return "\n".join(lines)


def extract_tar_stream(job, path, dest, members, overwrite, threads, password, codec=""):
    """Extract foo.tar.gz/.tar.xz/... by piping the outer stream into tar.

    7-Zip cannot apply member filters to a stream read from stdin, so when
    members are requested the tar is expanded to a temp dir first and the
    selected paths are then moved into place.
    """
    if password:
        raise ValueError("%s 不支持按成员解压，请先解压外层流或改用 7z/zip" % os.path.basename(path))
    p1 = subprocess.Popen([SEVENZ, "x", "-y", "-so", path], stdin=subprocess.DEVNULL,
                          stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    if members:
        staged = tempfile.mkdtemp(prefix="yuzip-tar-")
        stage = subprocess.Popen([SEVENZ, "x", "-si", "-ttar", "-y", "-o%s" % staged],
                                 stdin=p1.stdout, stdout=subprocess.DEVNULL,
                                 stderr=subprocess.DEVNULL)
        p1.stdout.close()
        job["procs"] = [p1, stage]
        job["proc"] = stage
        stage.wait()
        p1.wait()
        job["proc"] = None
        if job.get("cancelled"):
            shutil.rmtree(staged, ignore_errors=True)
            raise RuntimeError("任务已取消")
        if stage.returncode != 0:
            shutil.rmtree(staged, ignore_errors=True)
            raise RuntimeError("解压失败（退出码 %d）" % stage.returncode)
        # Staged names on disk are raw bytes; normalise the selection the same
        # way so a repaired "中文.txt" still matches the file we just wrote.
        wanted = set()
        for m in members:
            wanted.add(m.replace("\\", "/").lstrip("./"))
            wanted.add(pua_escape(m).replace("\\", "/").lstrip("./"))
        count = 0
        try:
            for root, _dirs, files in os.walk(staged):
                for fn in files:
                    src = os.path.join(root, fn)
                    rel = os.path.relpath(src, staged).replace(os.sep, "/")
                    if rel not in wanted:
                        continue
                    target = safe_join(dest, rel)
                    os.makedirs(os.path.dirname(target), exist_ok=True)
                    if not overwrite and os.path.exists(target):
                        continue
                    shutil.move(src, target)
                    count += 1
        finally:
            shutil.rmtree(staged, ignore_errors=True)
        return {"dest": dest, "method": "7zzs-tar-stream", "files": count}

    args = ["x", "-si", "-ttar", "-y", "-o%s" % dest,
            "-mmt=%d" % threads if threads else "-mmt=on"]
    if not overwrite:
        args.append("-aos")
    p2 = subprocess.Popen([SEVENZ] + args, stdin=p1.stdout, stdout=subprocess.PIPE,
                          stderr=subprocess.STDOUT, text=True, errors="surrogateescape")
    p1.stdout.close()
    job["procs"] = [p1, p2]
    job["proc"] = p2
    lines = []
    for line in p2.stdout:
        line = line.rstrip("\r\n")
        lines.append(line)
        if line.strip():
            job["log"].append(line)
            del job["log"][:-300]
    p2.wait()
    p1.wait()
    job["proc"] = None
    if job.get("cancelled"):
        raise RuntimeError("任务已取消")
    out = "\n".join(lines)
    if p2.returncode != 0:
        lowered = out.lower()
        if "wrong password" in lowered or "enter password" in lowered:
            raise PasswordRequired("密码错误或压缩包已损坏，请检查密码后重试")
        raise RuntimeError("解压失败（退出码 %d）" % p2.returncode)
    renamed, used = repair_extracted_names(dest, codec)
    result = {"dest": dest, "method": "7zzs-tar-stream", "output": out[-4000:]}
    if renamed:
        result["renamed"] = renamed
        result["filenameEncoding"] = used
        result["note"] = "文件名非 UTF-8，已按 %s 还原 %d 个名称" % (used.upper(), renamed)
    return result


def _raw_name_entries(root):
    """Yield (dirpath_bytes, disk_name_bytes, raw_name_bytes) for legacy names.

    7-Zip writes undecodable member names to disk in one of two ways, depending
    on the build:
      * 26.x passes the bytes through, so the name is not valid UTF-8 at all;
      * older builds park each byte in U+EF00..U+EFFF, which *is* valid UTF-8.
    We need both forms: `disk_name` is what actually exists on disk (for the
    rename source) and `raw_name` is the recovered original bytes (for decoding).
    """
    for dirpath, dirnames, filenames in os.walk(root.encode(), topdown=False):
        for name in list(dirnames) + list(filenames):
            try:
                text = name.decode("utf-8")
            except UnicodeDecodeError:
                yield dirpath, name, name          # raw bytes (26.x)
                continue
            if any(0xEF00 <= ord(ch) <= 0xEFFF for ch in text):
                yield dirpath, name, name_to_bytes(text)  # PUA escapes (old builds)


def repair_extracted_names(dest, codec=""):
    """Rename files/dirs 7-Zip wrote with raw non-UTF-8 bytes to real text.

    Extracting a legacy-encoded 7z/rar/tar leaves the archive's raw bytes on
    disk, which every file manager renders as mojibake. The bytes are the
    original name in some old code page, so decoding and renaming them makes
    the result look like the archive was UTF-8 all along.
    """
    found = list(_raw_name_entries(dest))
    if not found:
        return 0, ""

    if not codec or codec.lower() in ("utf-8", "utf8", "auto"):
        # Score the candidates on the names actually on disk.
        best, best_score = "", 0
        for cand in CODEPAGES:
            score = CODEPAGE_PRIOR.get(cand, 0)
            for _d, _disk, name in found:
                try:
                    score += score_decoded(name.decode(cand))
                except UnicodeDecodeError:
                    continue
            if score > best_score:
                best, best_score = cand, score
        if not best:
            return 0, ""
        codec = best

    renamed = 0
    for dirpath, disk_name, name in found:
        try:
            text = name.decode(codec)
        except UnicodeDecodeError:
            continue
        src = os.path.join(dirpath, disk_name)
        # Stay inside dest even if the archive stored slashes or "..".
        if "/" in text or text in (".", ".."):
            continue
        target = os.path.join(dirpath, text.encode("utf-8"))
        if os.path.exists(target):
            continue
        try:
            os.rename(src, target)
            renamed += 1
        except OSError:
            continue
    return renamed, codec


def member_filters(members, codec=""):
    """Turn selected member names into argv entries 7-Zip will actually match.

    Names shown in the UI may be repaired text ("中文.txt") or private-use
    placeholders, while the archive stores raw non-UTF-8 bytes. Matching works
    by bytes only, so every candidate is resolved back to the bytes stored in
    the archive and passed to 7-Zip as bytes.
    """
    out = []
    for m in members:
        if not isinstance(m, str):
            m = str(m)
        raw = None
        if has_raw_bytes(m):
            raw = name_to_bytes(m)
        elif codec and codec.lower() not in ("utf-8", "utf8", "auto"):
            try:
                raw = m.encode(codec)
            except (UnicodeEncodeError, LookupError):
                raw = None
        if raw is None:
            out.append(m)
        else:
            out.append(raw)
    return out


def do_extract(job, params):
    path = safe_path(params.get("path"), must_exist=True)
    uid = params.get("uid")
    allowed = check_acl(path, uid)
    if allowed is False:
        raise ValueError("当前用户没有读取该压缩包的权限")
    mismatch = detect_mislabeled(path)
    if mismatch:
        raise ValueError(mismatch)

    dest_arg = (params.get("dest") or "").strip()
    if dest_arg:
        dest = safe_path(dest_arg)
    else:
        # Default: a folder named after the archive, next to it. Trim the whole
        # compound suffix so foo.tar.gz becomes foo, not foo.tar.
        base = os.path.basename(path)
        for suffix in (".tar.gz", ".tar.bz2", ".tar.xz", ".tar.zst", ".tgz", ".tbz2", ".txz"):
            if base.lower().endswith(suffix):
                base = base[: -len(suffix)]
                break
        else:
            base = os.path.splitext(base)[0]
        stem = base or "extracted"
        dest = safe_path(os.path.join(os.path.dirname(path), stem))
    parent = os.path.dirname(dest) or dest
    if check_acl(parent, uid, "write") is False:
        raise ValueError("当前用户没有写入目标目录的权限")

    codec = params.get("codepage") or ""
    password = params.get("password") or ""
    if not password and params.get("useVault", True):
        saved = vault_unlock(uid, path)
        if saved:
            password = saved
    overwrite = bool(params.get("overwrite"))
    threads = params.get("threads")
    try:
        threads = int(threads) if threads not in (None, "", 0, "0") else 0
    except (TypeError, ValueError):
        threads = 0
    members = params.get("members") or None
    if members and not isinstance(members, list):
        raise ValueError("members 必须是数组")
    os.makedirs(dest, exist_ok=True)

    # Legacy code page repair path: ZIP only, no password (zipfile cannot decrypt).
    auto_cp = False
    if not codec and not password and zip_needs_codepage(path, password):
        # No code page chosen, but 7-Zip would produce garbled names: guess GBK,
        # the overwhelmingly common case for Chinese ZIPs, and say so.
        codec, auto_cp = "gbk", True
    if codec and is_zip(path) and not password and codec.lower() not in ("utf-8", "utf8", "auto"):
        count, skipped = extract_zip_with_codec(job, path, dest, codec, members, overwrite)
        result = {"dest": dest, "files": count, "skipped": skipped, "method": "zipfile-codepage",
                  "filenameEncoding": codec}
        if auto_cp:
            result["note"] = "文件名非 UTF-8，已自动按 GBK 还原；若不是中文乱码，请手动选择正确编码后重试"
        return result

    wrapper = tar_wrapper(path)
    if wrapper:
        return extract_tar_stream(job, path, dest, members, overwrite, threads, password, codec)

    args = ["x", "-mmt=%d" % threads if threads else "-mmt=on", "-o%s" % dest]
    if password:
        args.append("-p%s" % password)
    if not overwrite:
        args.append("-aos")  # skip files that already exist on disk
    # One "--" only: everything after it is a filename, and the first filename
    # must be the archive, with member filters following it.
    args += ["--", path]
    if members:
        args += member_filters(members, codec)
    rc, out = run7z(args, job=job)
    if rc != 0:
        lowered = (out or "").lower()
        if "wrong password" in lowered or "enter password" in lowered or "data error" in lowered:
            raise PasswordRequired("密码错误或压缩包已损坏，请检查密码后重试")
        raise RuntimeError("解压失败（退出码 %d）。若因文件名乱码，请在列表中切换编码后重试；若因加密请填写密码。" % rc)
    # A selection 7-Zip silently ignores is almost always a name mismatch: the
    # UI sent repaired text while the archive stores the original bytes. Only
    # treat it as an error when the selection was non-ASCII (an encoding
    # problem) and nothing pre-existed that -aos could have skipped.
    if members and overwrite:
        zero = re.search(r"Files:\s*0\b", out or "") or "No files to process" in (out or "")
        suspect = any(has_raw_bytes(m) or any(ord(ch) > 127 for ch in str(m)) for m in members)
        if zero and suspect:
            raise RuntimeError(
                "没有匹配到选中的文件（文件名编码可能不对）。请在「文件名编码」里选择正确的编码后重新打开，再勾选解压。")
    renamed, used = repair_extracted_names(dest, codec)
    result = {"dest": dest, "method": "7zzs", "output": out[-4000:]}
    if renamed:
        result["renamed"] = renamed
        result["filenameEncoding"] = used
        result["note"] = "文件名非 UTF-8，已按 %s 还原 %d 个名称" % (used.upper(), renamed)
    return result


def _drop_partial(out):
    """Remove a half-written archive plus any split volumes it produced."""
    base = os.path.basename(out)
    directory = os.path.dirname(out) or "."
    for name in (base,):
        try:
            os.unlink(os.path.join(directory, name))
        except OSError:
            pass
    try:
        for name in os.listdir(directory):
            rest = name[len(base) + 1:] if name.startswith(base + ".") else None
            if rest and rest.isdigit():
                try:
                    os.unlink(os.path.join(directory, name))
                except OSError:
                    pass
    except OSError:
        pass


def count_volumes(out):
    """Number of split parts produced for `out` (0 when it was not split)."""
    base = os.path.basename(out)
    directory = os.path.dirname(out) or "."
    count = 0
    try:
        for name in os.listdir(directory):
            if name.startswith(base + ".") and name[len(base) + 1:].isdigit():
                count += 1
    except OSError:
        return 0
    return count


def do_archive(job, params):
    sources = params.get("sources") or []
    if not isinstance(sources, list) or not sources:
        raise ValueError("请至少选择一个文件或目录")
    sources = [safe_path(p, must_exist=True) for p in sources]
    uid = params.get("uid")
    for p in sources:
        if check_acl(p, uid, "read") is False:
            raise ValueError("当前用户没有读取源文件的权限: %s" % p)
    out = safe_path(params.get("output"))
    if check_acl(os.path.dirname(out) or out, uid, "write") is False:
        raise ValueError("当前用户没有写入输出目录的权限")
    out_dir = os.path.dirname(out)
    for p in sources:
        if p == out:
            raise ValueError("输出文件不能与源文件相同: %s" % p)
        if os.path.isdir(p) and (out == p or out.startswith(p + os.sep)):
            raise ValueError("输出文件不能放在待压缩目录内部，否则归档会包含自身")
    fmt = params.get("fmt") or params.get("format") or "7z"
    level = params.get("level")
    try:
        level = int(level) if level not in (None, "") else 6
    except (TypeError, ValueError):
        level = 6
    level = max(1, min(9, level))
    threads = params.get("threads")
    try:
        threads = int(threads) if threads not in (None, "", 0, "0") else 0
    except (TypeError, ValueError):
        threads = 0
    volume = (params.get("volume") or "").strip()
    password = params.get("password") or ""
    utf8 = bool(params.get("utf8"))
    parent = os.path.dirname(out)
    if parent:
        os.makedirs(parent, exist_ok=True)

    common = ["-mx=%d" % level, "-mmt=%d" % threads if threads else "-mmt=on"]
    if password:
        common.append("-p%s" % password)
        if fmt == "7z":
            common.append("-mhe=on")
    # 7-Zip's Linux CLI (7zz/7zzs) always stores archive names as UTF-8 and has
    # no -mcu switch; passing it makes 7zz 25+/26+ fail with E_INVALIDARG
    # ("One or more arguments are invalid"). The old `utf8: true` default from
    # the UI therefore broke every archive. UTF-8 is the default, so do nothing.
    # A legacy code page is handled separately below via the Python writer.
    # The UI sends "0" for "no split"; -v0 is not a valid volume size.
    vol_args = ["-v%s" % volume] if volume and volume not in ("0", "0b", "0k", "0m", "0g") else []

    # GBK/Big5/Shift-JIS filename support. 7-Zip's Linux CLI has no reliable
    # legacy code-page switch for archive names, so for ZIP we use Python's
    # zipfile and write the encoded raw bytes ourselves (no mcu flag).
    wanted_cp = (params.get("archiveCodepage") or params.get("codepage") or "").strip().lower()
    if wanted_cp in ("utf-8", "utf8", "auto"):
        wanted_cp = ""
    tar_map = {
        "tar.gz": "gzip", "tgz": "gzip", "tar.bz2": "bzip2", "tbz2": "bzip2",
        "tar.xz": "xz", "txz": "xz",
    }
    # Formats that 7-Zip can extract but not create (no free encoder available).
    create_only = {
        "rar", "rar5", "zst", "zstd", "tar.zst", "tzst", "lzh", "lha", "arj",
    }
    base_fmt = fmt.lower()
    if wanted_cp and wanted_cp not in ("auto", "gbk", "big5", "cp936", "cp950", "cp932", "cp949", "shift-jis", "shift_jis", "euc-kr"):
        raise ValueError("不支持的文件名编码: %s" % wanted_cp)
    zip_like = ("zip", "jar", "whl", "apk", "epub", "docx", "xlsx", "pptx", "odt", "ods", "odp")
    if wanted_cp and base_fmt in zip_like:
        if password:
            raise ValueError("传统编码 ZIP 由内置写入器生成，不支持加密；请改用 UTF-8 编码并设置密码")
        codec = {"cp936": "gbk", "cp950": "big5", "shift-jis": "cp932", "shift_jis": "cp932", "euc-kr": "cp949"}.get(wanted_cp, wanted_cp)
        return zip_archive_with_codec(job, sources, out, codec, level, volume)
    if wanted_cp and base_fmt != "zip":
        raise ValueError("非 UTF-8 文件名编码目前仅支持 ZIP 格式，请选择 ZIP 或改用 UTF-8")
    if base_fmt in create_only:
        raise ValueError("7-Zip 可解压 %s，但没有开源压缩器可创建该格式；请用 7z/zip/tar.* 代替。" % fmt)
    if base_fmt in tar_map:
        # Stream tar through the selected compressor so standard .tar.gz etc. are produced.
        # With -so the FIRST non-switch argument is the archive name, not a source.
        # Without a placeholder 7-Zip would treat sources[0] as the archive name and
        # silently archive the current directory instead. The placeholder is never
        # written because everything goes to stdout.
        stream_dir = tempfile.gettempdir()
        dummy = os.path.join(stream_dir, ".yuzip-stream-%s.tar" % job["id"])
        try:
            os.unlink(dummy)
        except OSError:
            pass
        p1 = subprocess.Popen([SEVENZ, "a", "-ttar", "-so", "-y", "-bb0", dummy] + sources,
                              cwd=stream_dir,
                              stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL)
        # The level belongs to the compressor stage, not to the tar container,
        # otherwise `-mx` would be silently ignored for .tar.gz/.bz2/.xz.
        cmd2 = ([SEVENZ, "a", "-t%s" % tar_map[base_fmt], "-si", "-y",
                 "-mx=%d" % level] + (["-mmt=%d" % threads] if threads else ["-mmt=on"])
                + vol_args + ["--", out])
        p2 = subprocess.Popen(cmd2, stdin=p1.stdout, stdout=subprocess.PIPE,
                              stderr=subprocess.STDOUT, text=True,
                              errors="surrogateescape", bufsize=1)
        p1.stdout.close()
        job["proc"] = p2
        # Keep both ends so cancelling also stops the tar producer.
        job["procs"] = [p1, p2]
        lines = []
        for line in p2.stdout:
            line = line.rstrip("\r\n")
            if line.strip():
                lines.append(line)
                job["log"].append(line)
                del job["log"][:-300]
        p2.wait()
        p1.wait()
        job["proc"] = None
        job["procs"] = []
        if job.get("cancelled"):
            _drop_partial(out)
            raise RuntimeError("任务已取消")
        if p2.returncode != 0 or p1.returncode != 0:
            _drop_partial(out)
            raise RuntimeError("压缩失败（tar 管道退出码 %d/%d）" % (p1.returncode, p2.returncode))
        return {"output": out, "format": fmt, "method": "7zzs-tar-pipe",
                "volumes": count_volumes(out),
                "outputLog": "\n".join(lines[-100:])}

    # Plain formats handled directly by 7-Zip: 7z, zip, tar, gz, bz2, xz
    type_map = {"gz": "gzip", "bz2": "bzip2", "xz": "xz", "7z": "7z", "zip": "zip", "tar": "tar"}
    ztype = type_map.get(base_fmt, base_fmt)
    args = ["a", "-t%s" % ztype] + common + vol_args + ["--", out] + sources
    try:
        rc, out_log = run7z(args, job=job)
    except Exception:
        _drop_partial(out)
        raise
    if rc != 0:
        _drop_partial(out)
        raise RuntimeError("压缩失败（退出码 %d）: %s" % (rc, out_log[-800:]))
    return {"output": out, "format": fmt, "method": "7zzs",
            "volumes": count_volumes(out), "outputLog": out_log[-4000:]}


# ---------------------------------------------------------------------------
# HTTP handler
# ---------------------------------------------------------------------------

class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        # UnixStreamServer uses a string as client_address, which
        # BaseHTTPRequestHandler.address_string() cannot index.
        client = str(self.client_address) if self.client_address else "-"
        log("%s - %s" % (client, fmt % args))

    def _path(self):
        raw = urllib.parse.urlsplit(self.path).path
        if GATEWAY_PREFIX and raw.startswith(GATEWAY_PREFIX + "/"):
            raw = raw[len(GATEWAY_PREFIX):]
        elif GATEWAY_PREFIX and raw == GATEWAY_PREFIX:
            raw = "/"
        return urllib.parse.unquote(raw)

    def _uid(self):
        return self.headers.get("X-Trim-Userid", "")

    def do_GET(self):
        path = self._path()
        if path in ("/api/ping", "/api/config"):
            rc, ver = run7z(["i"], timeout=10)
            m = re.search(r"Version\s*:\s*([\d.]+)", ver or "")
            uid = self._uid()
            home = ""
            if str(uid).isdigit():
                for vol in range(1, 10):
                    guess = "/vol%d/%d" % (vol, int(uid))
                    if os.path.isdir(guess):
                        home = guess
                        break
            json_response(self, 200, {
                "ok": True, "app": APP_NAME, "engine": m.group(1) if m else "7-Zip",
                "codepages": codepage_choices(),
                "formats": ["7z", "zip", "tar", "tar.gz", "tar.bz2", "tar.xz", "gz", "bz2", "xz"],
                "extractOnly": ["rar", "rar5", "zst", "zstd", "arj", "lzh", "iso", "cab", "wim"],
                "home": home,
            })
            return
        if path == "/api/jobs":
            json_response(self, 200, {"ok": True, "jobs": list_jobs()})
            return
        if path == "/api/job":
            q = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
            jid = q.get("id", [""])[0]
            view = job_view(jid)
            if not view:
                error(self, 404, "任务不存在")
            else:
                json_response(self, 200, {"ok": True, "job": view})
            return
        if path.startswith("/api/"):
            error(self, 404, "未知接口")
            return
        # static files
        rel = path.lstrip("/") or "index.html"
        target = os.path.realpath(os.path.join(WWW_DIR, rel))
        if not target.startswith(os.path.realpath(WWW_DIR) + os.sep) and target != os.path.realpath(WWW_DIR):
            error(self, 403, "forbidden")
            return
        if os.path.isdir(target):
            target = os.path.join(target, "index.html")
        if not os.path.isfile(target):
            error(self, 404, "not found")
            return
        ext = os.path.splitext(target)[1].lower()
        mime = {
            ".html": "text/html; charset=utf-8", ".js": "text/javascript; charset=utf-8",
            ".css": "text/css; charset=utf-8", ".png": "image/png", ".svg": "image/svg+xml",
            ".ico": "image/x-icon", ".json": "application/json; charset=utf-8",
        }.get(ext, "application/octet-stream")
        with open(target, "rb") as f:
            data = f.read()
        self.send_response(200)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        self.wfile.write(data)

    def do_POST(self):
        path = self._path()
        if not path.startswith("/api/"):
            error(self, 404, "未知接口")
            return
        try:
            data = read_json(self)
        except Exception as exc:
            error(self, 400, "请求格式错误: %s" % exc)
            return
        uid = self._uid()
        if uid and str(uid).isdigit():
            data["uid"] = int(uid)

        if path == "/api/jobs/clear":
            with JOBS_LOCK:
                for jid in [j for j, v in JOBS.items() if v.get("done")]:
                    JOBS.pop(jid, None)
            json_response(self, 200, {"ok": True})
            return

        if path == "/api/cancel":
            jid = data.get("id", "")
            with JOBS_LOCK:
                job = JOBS.get(jid)
                procs = list(job.get("procs") or []) if job else []
                proc = job.get("proc") if job else None
            if job:
                job["cancelled"] = True
            if proc and proc not in procs:
                procs.append(proc)
            alive = [p for p in procs if p and p.poll() is None]
            for p in alive:
                try:
                    p.terminate()
                except Exception:
                    pass
            stopped = False
            for p in alive:
                try:
                    p.wait(timeout=5)
                    stopped = True
                except Exception:
                    try:
                        p.kill()
                        stopped = True
                    except Exception:
                        pass
            json_response(self, 200, {"ok": True, "cancelled": stopped})
            return

        if path == "/api/list":
            # Listing is quick and the UI renders it inline, so answer directly
            # instead of handing the caller a job id it would have to poll.
            job = {"id": "-", "kind": "list", "progress": 0, "log": [],
                   "proc": None, "procs": [], "cancelled": False}
            try:
                result = do_list(job, data)
            except PasswordRequired as exc:
                error(self, 401, str(exc), needPassword=True)
                return
            except Exception as exc:
                error(self, 400, str(exc))
                return
            result["ok"] = True
            json_response(self, 200, result)
            return

        if path == "/api/browse":
            try:
                result = browse_dirs(data.get("path") or "", uid)
            except Exception as exc:
                error(self, 400, str(exc))
                return
            result["ok"] = True
            json_response(self, 200, result)
            return

        if path == "/api/vault":
            action = data.get("action") or "list"
            uid = data.get("uid")
            try:
                if action == "list":
                    items = vault_list(uid)
                elif action == "save":
                    vault_remember(uid, data.get("password"), data.get("label"),
                                   data.get("path"))
                    items = vault_list(uid)
                elif action == "delete":
                    vault_forget(uid, data.get("id"))
                    items = vault_list(uid)
                else:
                    error(self, 400, "未知操作: %s" % action)
                    return
            except Exception as exc:
                error(self, 500, "密码库操作失败: %s" % exc)
                return
            # Passwords are only ever sent back to the owning gateway user.
            safe = [{"id": it.get("id"), "label": it.get("label"),
                     "path": it.get("path"), "password": it.get("password")}
                    for it in items]
            json_response(self, 200, {"ok": True, "items": safe,
                                      "defaults": uid})
            return

        routes = {"/api/extract": do_extract, "/api/archive": do_archive}
        fn = routes.get(path)
        if not fn:
            error(self, 404, "未知接口")
            return
        jid = new_job(path.rsplit("/", 1)[-1], data.get("title") or "")
        threading.Thread(target=worker, args=(jid, fn, data), daemon=True).start()
        json_response(self, 202, {"ok": True, "id": jid})


class UnixServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True
    allow_reuse_address = True


def main():
    if not os.path.isfile(SEVENZ):
        log("ERROR: 7zzs not found at %s" % SEVENZ)
        sys.exit(1)
    if os.path.exists(SOCKET_PATH):
        os.unlink(SOCKET_PATH)
    os.makedirs(os.path.dirname(SOCKET_PATH), exist_ok=True)
    server = UnixServer(SOCKET_PATH, Handler)
    os.chmod(SOCKET_PATH, 0o666)
    log("serving %s on %s (www=%s)" % (GATEWAY_PREFIX, SOCKET_PATH, WWW_DIR))
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        if os.path.exists(SOCKET_PATH):
            os.unlink(SOCKET_PATH)


if __name__ == "__main__":
    main()
