#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""YuZip 后端 —— 运行在 fnOS 统一网关之后的 Unix-socket HTTP 服务。

    只用 Python 3 标准库：压缩交给内置的静态 7-Zip（7zzs），
    旧式编码文件名的 ZIP 则由 Python zipfile 处理，以便按代码页修复乱码。
"""

import collections
import ctypes
import ctypes.util
import hashlib
import hmac
import json
import os
import re
import shutil
import socket
import socketserver
import struct
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
import uuid
import zipfile
import zlib
from http.server import BaseHTTPRequestHandler

# 可选依赖：charset_normalizer 缺省时回退到内置的字节评分逻辑。
try:
    from charset_normalizer import from_bytes as charset_from_bytes
except ImportError:
    charset_from_bytes = None

# AES 加速后端：pycryptodome → libcrypto EVP(ctypes) → openssl CLI → 纯 Python；
# 内置运行时的 OpenSSL 已静态链进 libpython，NAS 上没有 openssl 也能用 AES-NI。
try:
    from Crypto.Cipher import AES as _PyCryptoAES
except ImportError:
    _PyCryptoAES = None
_AES_ECB_CACHE = {}       # key -> 可复用的 ECB cipher（无需每次重新做密钥扩展）
_AES_ECB_CACHE_MAX = 16
_EVP_AES = None           # libcrypto EVP 函数集（首次使用时初始化）
_EVP_AES_FAILED = False   # 初始化失败后不再重试，避免每次解密都去 dlopen

APP_NAME = "com.yu.yuzip"
APPDEST = os.environ.get("TRIM_APPDEST", os.path.dirname(os.path.abspath(__file__)))
WWW_DIR = os.environ.get("YUZIP_WWW", os.path.join(APPDEST, "www"))
SEVENZ = os.environ.get("YUZIP_7Z", os.path.join(APPDEST, "bin", "7zzs"))
GATEWAY_PREFIX = os.environ.get("GATEWAY_PREFIX", "/app/com-yu-yuzip").rstrip("/")
SOCKET_PATH = os.environ.get("SOCKET_PATH", os.path.join(APPDEST, "app.sock"))
API_SOCKET = "/var/run/trim_open_gateway_apiscope.socket"

VOL_RE = re.compile(r"^/vol\d+(/|$)")
VOL_ROOT_RE = re.compile(r"^/vol\d+$")
JOBS = {}
JOBS_LOCK = threading.Lock()

MAX_BODY = 2 * 1024 * 1024
JOB_KEEP_SECONDS = 3600
JOB_MAX = 200

# ----------> 任务并行 <---------
# 同一时刻最多跑 MAX_PARALLEL 个任务，其余 FIFO 等待；上限可持久化。
DEFAULT_PARALLEL = 3
PARALLEL_MIN, PARALLEL_MAX = 1, 16
# 持久化文件放在运行数据目录（TRIM_PKGVAR 为官方注入变量）。
PARALLEL_FILE = os.environ.get("YUZIP_PARALLEL_FILE", os.path.join(
    os.environ.get("TRIM_PKGVAR") or APPDEST,
    "parallel.json"))
PARALLEL_LOCK = threading.Lock()
# 并行数在内存里缓存一份：/api/jobs 每秒轮询都要读它，不必每次访问磁盘。
# 只在启动后首次读取时落盘取值，set_parallel 写盘成功后同步更新缓存。
_PARALLEL_CACHE = None
_JOB_QUEUE = collections.deque()   # 等待中的任务（任务号、函数、参数）
_RUNNING = 0
_ENGINE_VERSION = None   # 首次调用 /api/config 时缓存；7z 版本运行时不会变化
_FORMAT_CACHE = {}       # 路径 -> (大小, mtime_ns, 格式)：避免列表/解压反复嗅探同一文件
_FORMAT_CACHE_MAX = 256  # 缓存上限，防止长期运行后无限增长
# ZIP 前缀探测要读文件尾部 64 KiB；同一个大文件在列表/解压流程里会被问好几次，
# 按 (大小, mtime_ns) 缓存结果，避免 SMB 上反复读同一段尾部。
_ZIP_PREFIX_CACHE = {}
_ZIP_PREFIX_CACHE_MAX = 256


def engine_version():
    """返回内置的 7-Zip 版本，只在首次调用时启动一次二进制程序。"""
    global _ENGINE_VERSION
    if _ENGINE_VERSION is None:
        try:
            rc, ver = run7z(["i"], timeout=10)
            m = re.search(r"Version\s*:\s*([\d.]+)", ver or "")
            _ENGINE_VERSION = m.group(1) if m else "7-Zip"
        except Exception:
            return "7-Zip"
    return _ENGINE_VERSION


def get_parallel():
    global _PARALLEL_CACHE
    if _PARALLEL_CACHE is not None:
        return _PARALLEL_CACHE
    try:
        with open(PARALLEL_FILE, "r", encoding="utf-8") as fh:
            n = int(json.load(fh).get("max"))
        _PARALLEL_CACHE = max(PARALLEL_MIN, min(PARALLEL_MAX, n))
    except Exception:
        _PARALLEL_CACHE = DEFAULT_PARALLEL
    return _PARALLEL_CACHE


def set_parallel(n):
    try:
        n = max(PARALLEL_MIN, min(PARALLEL_MAX, int(n)))
    except (TypeError, ValueError):
        raise ValueError("并行任务数必须是 %d-%d 的整数" % (PARALLEL_MIN, PARALLEL_MAX))
    directory = os.path.dirname(PARALLEL_FILE)
    if directory:
        os.makedirs(directory, exist_ok=True)
    tmp = PARALLEL_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump({"max": n}, fh)
    os.replace(tmp, PARALLEL_FILE)
    global _PARALLEL_CACHE
    _PARALLEL_CACHE = n
    return n

# ----------> 辅助函数 <---------

def log(msg):
    # 命令行可能携带原始文件名字节（代理转义），暂存到专用区，避免记录文件名时整个请求崩掉。
    try:
        msg = "%s" % msg
    except Exception:
        pass
    print("[YuZip] %s %s" % (time.strftime("%Y-%m-%d %H:%M:%S"), json_safe(msg)), flush=True)


def json_safe(obj):
    """递归把字符串中的原始字节转成专用区文本，保证响应能编码成 JSON。"""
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
    """压缩包需要密码时抛出，前端据此弹出密码框而不是红字错误。"""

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
    """校验用户（前端）提供的 /volN/... 路径。"""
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
    # 返回解析后的路径：校验与后续读写针对同一个名称，防止符号链接绕过。
    return real


def stat_sources(paths, uid):
    """返回每个源文件的大小/类型信息，以便界面显示文件列表。"""
    out = []
    for raw in paths:
        item = {"path": raw, "size": 0, "files": 0, "dir": False, "error": ""}
        try:
            p = safe_path(raw, must_exist=True)
            item["path"] = p
            if acl_denied(p, uid, "read"):
                raise ValueError("没有读取权限")
            if os.path.isdir(p):
                item["dir"] = True
                for root, _dirs, files in os.walk(p):
                    for name in files:
                        try:
                            item["size"] += os.path.getsize(os.path.join(root, name))
                            item["files"] += 1
                        except OSError:
                            pass
            else:
                item["size"] = os.path.getsize(p)
                item["files"] = 1
        except Exception as exc:
            item["error"] = str(exc)
        out.append(item)
    return out


def authorized_roots(uid):
    """列出当前用户可访问的存储根目录，供文件浏览器顶部快捷跳转。

    不做全盘扫描，只枚举每个卷的根目录与当前用户的主目录：这些地方
    几乎覆盖了用户授过权的常用起点，列举时仍按 ACL 与真实访问能力复核。
    """
    roots = []
    seen = set()
    uid_text = str(uid)

    def add(path, label):
        if path in seen or not os.path.isdir(path):
            return
        try:
            if acl_denied(path, uid, "read"):
                return
        except Exception:
            return
        seen.add(path)
        roots.append({"path": path, "label": label})

    for number in range(1, 10):
        root = "/vol%d" % number
        if not os.path.isdir(root):
            continue
        add(root, "卷 %d" % number)
        home = os.path.join(root, uid_text)
        if os.path.isdir(home):
            add(home, "卷 %d · 用户目录" % number)
    return roots


def browse_dirs(path, uid):
    """列出 /volN/... 下的文件或文件夹供路径选择器使用；允许卷根与用户主目录根本身。"""
    if not path:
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
            is_dir = os.path.isdir(child)
            is_file = os.path.isfile(child)
        except OSError:
            continue
        if not (is_dir or is_file) or acl_denied(child, uid, "read"):
            continue
        entries.append({"name": name, "path": child, "dir": is_dir})
    return {"path": real, "entries": entries}


def safe_join(base, member):
    """将一个压缩包成员拼接到 base 下，拒绝目录穿越/绝对路径。"""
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
    return target_real


def unique_target(path):
    """目标路径已被占用时，按 7-Zip 的规则给出一个不冲突的新名字。

    序号插在最后一个扩展名之前：a.txt → a_1.txt、a.tar.gz → a.tar_1.gz；
    没有扩展名（或只有开头一个点，如 .gitignore）时接在末尾：README → README_1。
    """
    if not os.path.exists(path):
        return path
    folder, name = os.path.split(path)
    stem, ext = os.path.splitext(name)
    number = 1
    while True:
        candidate = os.path.join(folder, "%s_%d%s" % (stem, number, ext))
        if not os.path.exists(candidate):
            return candidate
        number += 1


# 7-Zip 用两种不同的方式表示它无法解码的文件名字节：
#   * 旧版本（<= 24.x）把每个字节映射到专用区的 U+EF00+byte；
#   * 当前版本（26.x）直接透传原始字节，于是 Python 的文件系统
#     解码会把它们变成代理转义（U+DC80..U+DCFF）。
PUA_BASE = 0xEF00
SUR_BASE = 0xDC00


def has_raw_bytes(name):
    """当名称携带的是无法解码的文件名字节而非文本时为 True。"""
    return any(0xEF00 <= ord(ch) <= 0xEFFF or 0xDC80 <= ord(ch) <= 0xDCFF
               for ch in name)


def pua_escape(name):
    """把名称中的原始字节暂存为专用区文本（U+EF00+byte），使其能编码成 JSON。
        必须整名转换：旧式编码里某些字节序列本身就是合法 UTF-8，只重写代理字符会在还原时丢字节。
    """
    if not any(0xDC80 <= ord(ch) <= 0xDCFF for ch in name):
        return name
# 其余字节映射为 U+EF00+byte，两种形式都能 1:1 转回。
    return "".join(chr(b) if b < 0x80 else chr(PUA_BASE + b)
                   for b in name_to_bytes(name))


def name_to_bytes(name):
    """把 7-Zip 列表中的名称还原为压缩包里存储的原始字节。"""
    if any(0xEF00 <= ord(ch) <= 0xEFFF for ch in name):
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
    """按选定代码页重新解码成员名（7-Zip 给出的名称可能是 PUA 或代理转义）。"""
    if not codec or codec.lower() in ("utf-8", "utf8", "auto"):
        return pua_escape(name)
    try:
        if from_bytes:
            return name_to_bytes(name).decode(codec)
        return name.encode("cp437").decode(codec)
    except (UnicodeEncodeError, UnicodeDecodeError, LookupError):
        return pua_escape(name)


def looks_garbled(name):
    """当列表中的名称不是纯文本（即字节并非 UTF-8）时为 True。"""
    return has_raw_bytes(name) or any(0x2500 <= ord(ch) <= 0x259F for ch in name) or bool(
        re.search(r"[ÃÂÐÑÒÓÔÕÖØÙÚÛÜÝÞß][\x80-\xff]", name)
    )


CODEPAGES = ("gbk", "gb18030", "big5", "cp932", "cp949", "cp850", "cp437")


def score_decoded(text):
    """粗评解码结果像不像真实文件名：汉字加分，半角片假名、控制字符、未知区段扣分。"""
    score = 0
    for ch in text:
        cp = ord(ch)
        if cp < 0x20 or 0x7F <= cp <= 0x9F:
            score -= 5
        elif 0xFF61 <= cp <= 0xFF9F:
            # 半角片假名：CP932 误吞 GBK 字节时的典型产物。
            score -= 3
        elif 0x3040 <= cp <= 0x30FF:
            score += 1  # 真正的假名
        elif 0x4E00 <= cp <= 0x9FFF or 0x3400 <= cp <= 0x4DBF:
            score += 3
        elif 0xAC00 <= cp <= 0xD7AF:
            score += 3
        elif cp >= 0xF900:
            score -= 2  # 专用区/兼容性副产物
    return score


# 面向中文 Windows 生成的旧式压缩包，得分相同时优先 GBK/Big5。
CODEPAGE_PRIOR = {"gbk": 2, "big5": 1}


def pick_codepage(names):
    """选出最能解释这些名称字节的代码页；优先 charset_normalizer，缺失时用内置评分。"""
    if not names:
        return ""
    if charset_from_bytes is not None:
        # 把名称的原始字节拼在一起判定；单个短文件名可能没有足够统计信息。
        blob = b"\n".join(name_to_bytes(n) for n in names if n)
        if blob:
            try:
                matches = charset_from_bytes(blob).best()
                if matches and matches.encoding:
                    enc = matches.encoding.lower().replace("_", "-")
                    aliases = {"gb2312": "gbk", "cp936": "gbk", "gb18030": "gb18030",
                               "big5": "big5", "cp950": "big5", "shift-jis": "cp932",
                               "shift_jis": "cp932", "cp932": "cp932", "euc-kr": "cp949",
                               "cp949": "cp949"}
                    if enc in aliases:
                        return aliases[enc]
            except Exception:
                pass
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
    """为含有无法解码名称的列表挑选旧式代码页。"""
    return pick_codepage([e.get("Path", "") for e in entries if has_raw_bytes(e.get("Path", ""))])


def codepage_choices():
    return [
        {"value": "", "label": "自动 / UTF-8（默认）"},
        {"value": "gbk", "label": "GBK / CP936（简体中文）"},
        {"value": "gb18030", "label": "GB18030（简体中文扩展）"},
        {"value": "big5", "label": "Big5 / CP950（繁体中文）"},
        {"value": "cp932", "label": "Shift-JIS / CP932（日文）"},
        {"value": "cp949", "label": "EUC-KR / CP949（韩文）"},
        {"value": "cp437", "label": "CP437（DOS 西欧）"},
        {"value": "cp850", "label": "CP850（DOS 拉丁）"},
    ]


def check_acl(path, uid, mode="read"):
    """为当前网关用户调用 trim.file.checkUserACL：True 允许、False 拒绝、None 无法检查。"""
    token = os.environ.get("TRIM_API_TOKEN", "")
    if not token:
        # 没有网关 token 说明不在网关之后（本地开发），没有可校验对象，直接放行。
        return None
    if not uid:
        # 网关注入的用户 ID 缺失，说明请求并非来自网关，拒绝。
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
        # ACL 服务不可达时必须拒绝，绝不能退化成所有人可读写。
        log("ACL check failed (%s), denying" % exc)
        return False


def nearest_existing(path):
    """向上找到第一个已存在的目录；用于在目标目录尚未创建时检查写权限。"""
    cur = path
    for _ in range(64):
        if os.path.isdir(cur):
            return cur
        parent = os.path.dirname(cur)
        if not parent or parent == cur:
            return cur
        cur = parent
    return cur


def acl_denied(path, uid, mode="read"):
    """网关 ACL 判定为拒绝时，判断是否应当真正拦下这次操作。

    trim.file.checkUserACL 在「路径不存在」或「应用无权读取路径状态」时统一回 false，
    因此 false 并不等于「用户没有权限」。先看路径是不是用户自己的存储目录且进程确实可访问，
    是的话直接放行，连网关都不用问；其余情况再走网关 + 上级目录复核。
    """
    # 快速放行：网关调用要新建 AF_UNIX 连接并同步等待返回，自有存储且真实可访问时
    # 没必要付这笔开销；列表选择器一次会检查几十个子目录，这里省得很明显。
    fast_target = nearest_existing(path) if mode == "write" else path
    if _own_storage(fast_target, uid):
        try:
            if mode == "write":
                fast_ok = os.path.isdir(fast_target) and os.access(fast_target, os.W_OK | os.X_OK)
            else:
                fast_ok = os.access(fast_target, os.R_OK)
        except OSError:
            fast_ok = False
        if fast_ok:
            return False
    if check_acl(path, uid, mode) is not False:
        return False
    if mode == "write":
        target = nearest_existing(path)
        if target != path and check_acl(target, uid, mode) is not False:
            return False
    else:
        target = path
    if not _own_storage(target, uid):
        log("ACL denied: %s uid=%s mode=%s (not own storage)" % (path, uid, mode))
        return True
    try:
        if mode == "write":
            ok = os.path.isdir(target) and os.access(target, os.W_OK | os.X_OK)
        else:
            ok = os.access(target, os.R_OK)
    except OSError:
        ok = False
    if not ok:
        log("ACL denied: %s uid=%s mode=%s (no real access)" % (path, uid, mode))
        return True
    # 记录不一致，便于排查设备上的 ACL 配置问题；不阻断用户操作。
    log("ACL said denied, allowing own storage path: %s (%s)" % (path, mode))
    return False


def _own_storage(path, uid):
    """路径是否位于该网关用户自己的存储目录 /volN/<uid> 之内。"""
    if not str(uid).isdigit():
        return False
    parts = os.path.normpath(path).split(os.sep)
    # parts 形如 ["", "vol1", "1000", ...]
    return len(parts) >= 3 and parts[1].startswith("vol") and parts[2] == str(uid)


def mask_secrets(argv):
    """在记录命令行之前隐藏 -p<password> 的值。"""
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


# ----------> 密码库 <---------
# 按网关用户分别存储，权限 0600，绝不以明文回传浏览器。

VAULT_FILE = os.environ.get("YUZIP_VAULT", os.path.join(
    os.environ.get("TRIM_PKGVAR") or APPDEST,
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
    # 从一开始就以 0600 创建：该文件保存的是明文密码。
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
    """某个用户已保存的密码条目（包含密码：用户自己拥有这些密码）。"""
    with VAULT_LOCK:
        items = _vault_load().get(_vault_key(uid)) or []
    return [it for it in items if isinstance(it, dict) and it.get("password")]


def vault_remember(uid, password, label="", path=""):
    """保存一次密码；若已存在则更新其标签/路径。"""
    # 密码必须原样保存：首尾空格可能是密码的一部分，不能再 strip 掉。
    password = password if password is not None else ""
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


def vault_update(uid, entry_id, password, label):
    """按条目 id 修改密码或备注；密码不能为空。"""
    # 同 vault_remember：密码首尾空格是内容的一部分，不做裁剪。
    password = password if password is not None else ""
    if not password:
        return False
    with VAULT_LOCK:
        data = _vault_load()
        key = _vault_key(uid)
        items = data.get(key) or []
        found = False
        for it in items:
            if isinstance(it, dict) and it.get("id") == entry_id:
                it["password"] = password
                if label is not None:
                    it["label"] = (label or "未命名").strip()
                found = True
                break
        if found:
            data[key] = items
            _vault_save(data)
        return found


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
    """依次尝试已保存的密码，返回可用的那个，没有则返回空串。"""
    if not path:
        return ""
    items = vault_list(uid)
    if not items:
        return ""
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
    """快速探测：这个密码能否让 7-Zip 读取该压缩包？"""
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
    # -y 必须紧跟命令：若调用方用 -- 结束开关解析，末尾的 -y 会被当成文件名。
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
        # 捕获输出时保留空行：l -slt 以空行分隔成员块，丢掉会把所有条目粘连。
        lines.append(line)
        if line.strip():
            job["log"].append(line)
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
    """用 Python 直接写 ZIP 头，使成员名保持 GBK/Big5 等原始字节（UTF-8 标志位清零）。"""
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
                # 目录记录用于保留空文件夹（ZIP 以结尾斜杠识别）。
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
    # 传统 ZIP 尾部用 32 位存大小/偏移、16 位存条目数，越界直接拒绝，不写 ZIP64。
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
        # 失败或取消后不要留下被截断的压缩包；但绝不删除运行前就存在的用户文件。
        preexisting = job.get("_preexisting") or set()
        if os.path.basename(out) not in preexisting:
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
            # 本地文件头：deflate，不设置 UTF-8 标志，占位符稍后修补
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
            fh.seek(offset + 14)
            fh.write(struct.pack("<3L", crc, csize, usize))
            fh.seek(end)
            central.append((name, crc, csize, usize, offset, dtime, ddate, False))
            job["progress"] = int((i + 1) * 100 / total)
            job["log"].append(arc)

        cd_start = fh.tell()
        for name, crc, csize, usize, offset, dtime, ddate, is_dir in central:
            method = 0 if is_dir else 8
# 创建者设为 UNIX (3)，external_attr 才能携带真实 mode 位。
            made_by = (3 << 8) | 20
            ext_attr = ((0o40755 if is_dir else 0o100644) & 0xFFFF) << 16
            fh.write(struct.pack("<4s6H3L5H2L", b"PK\x01\x02", made_by, 20, 0, method,
                                 dtime, ddate, crc, csize, usize, len(name), 0, 0, 0, 0,
                                 ext_attr, offset) + name)
        cd_size = fh.tell() - cd_start
        fh.write(struct.pack("<4s4H2LH", b"PK\x05\x06", 0, 0, len(central), len(central),
                             cd_size, cd_start, 0))


def zip_archive_aes(job, sources, out, password, encoding="gbk", level=6):
    """用 WinZip AES-256 加密写 ZIP，密码按指定编码（而非固定 UTF-8）派生密钥。

    7-Zip 的 -p 只按 UTF-8 字节派生密钥，CLI 也没有编码开关；要压出「GBK 密码」
    这类与老工具互操作的包，只能自己写加密头。格式遵循 WinZip AES 规范：
    method=99 + 0x9901 扩展字段（strength=3），每成员 salt(16)+verifier(2)+
    AES-CTR(deflate 原始流)+HMAC-SHA1 密文认证(10)，与解压端 extract_zip_aes 对应。
    """
    import struct
    import zlib

    try:
        pwbytes = password.encode(encoding)
    except (UnicodeEncodeError, LookupError):
        raise ValueError("密码编码 %s 无效或无法表示输入的密码" % encoding)

    entries = []
    for src in sources:
        if os.path.isdir(src):
            base = os.path.basename(os.path.normpath(src))
            for root, dirs, files in os.walk(src):
                dirs.sort()
                rel_root = os.path.relpath(root, src).replace(os.sep, "/")
                if rel_root == ".":
                    rel_root = ""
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
    # 与传统编码 ZIP 同样的 32 位头部限制，不写 ZIP64。
    if len(entries) > 65535:
        raise ValueError("文件数量超过 65535 个；请减少文件或改用 7z 格式")
    total_bytes = 0
    for full, _arc, is_dir in entries:
        if is_dir:
            continue
        try:
            total_bytes += os.path.getsize(full)
        except OSError:
            pass
        if total_bytes > 0xFFFFFFFE:
            raise ValueError("总大小超过 4 GB；请改用 7z 格式")
    total = max(1, len(entries))
    level = max(1, min(9, int(level or 6)))
    # WinZip AES-256：salt 固定 16 字节，密码派生 66 字节 = key32 + mac32 + verifier2。
    aes_extra = struct.pack("<HHH2sBH", 0x9901, 7, 1, b"AE", 3, 8)
    parent = os.path.dirname(out)
    if parent:
        os.makedirs(parent, exist_ok=True)

    try:
        with open(out, "wb") as fh:
            central = []
            chunk_size = 1024 * 1024
            for i, (full, arc, is_dir) in enumerate(entries):
                if job.get("cancelled"):
                    raise RuntimeError("任务已取消")
                # 成员名按 UTF-8 存并置 0x800 标志：加密包不需要乱码修复，名称编码是独立选项。
                name = arc.encode("utf-8")
                st = os.stat(full)
                dtime, ddate = _dos_datetime(st.st_mtime)
                if is_dir:
                    offset = fh.tell()
                    fh.write(struct.pack("<4s5H3L2H", b"PK\x03\x04", 20, 0, 0, dtime, ddate,
                                         0, 0, 0, len(name), 0) + name)
                    central.append((name, 0, 0, 0, offset, dtime, ddate, True, 0))
                    job["progress"] = int((i + 1) * 100 / total)
                    continue
                offset = fh.tell()
                salt = os.urandom(16)
                derived = hashlib.pbkdf2_hmac("sha1", pwbytes, salt, 1000, 66)
                key, mac, verifier = derived[:32], derived[32:64], derived[64:66]
                # 本地文件头：method=99。compress_size 先占位（写完密文后回填真实值），
                # uncompressed_size 是真实大小。
                fh.write(struct.pack("<4s5H3L2H", b"PK\x03\x04", 20, 1, 99, dtime, ddate,
                                     0, 0, st.st_size, len(name), len(aes_extra))
                         + name + aes_extra + salt + verifier)
                co = zlib.compressobj(level, zlib.DEFLATED, -15)
                ctr = _AES_CTR(key)
                hm = hmac.new(mac, digestmod=hashlib.sha1)
                crc = 0
                usize = 0
                csize = len(salt) + len(verifier)
                with open(full, "rb") as sf:
                    while True:
                        chunk = sf.read(chunk_size)
                        if not chunk:
                            break
                        if job.get("cancelled"):
                            raise RuntimeError("任务已取消")
                        usize += len(chunk)
                        crc = zlib.crc32(chunk, crc)
                        data = co.compress(chunk)
                        if data:
                            # HMAC 覆盖的是加密后的密文（与解压端对应），不是压缩数据本身。
                            enc = ctr.decrypt(data)   # CTR 加密与解密是同一操作
                            hm.update(enc)
                            fh.write(enc)
                            csize += len(data)
                tail = co.flush()
                if tail:
                    enc = ctr.decrypt(tail)
                    hm.update(enc)
                    fh.write(enc)
                    csize += len(tail)
                fh.write(hm.digest()[:10])
                csize += 10
                crc &= 0xFFFFFFFF
                end = fh.tell()
                fh.seek(offset + 14)
                fh.write(struct.pack("<3L", crc, csize, st.st_size))
                fh.seek(end)
                central.append((name, crc, csize, st.st_size, offset, dtime, ddate, False, len(aes_extra)))
                job["progress"] = int((i + 1) * 100 / total)
                job["log"].append(arc)

            cd_start = fh.tell()
            for name, crc, csize, usize, offset, dtime, ddate, is_dir, extra_len in central:
                method = 0 if is_dir else 99
                flag = 1 if not is_dir else 0   # 置位 bit0 表示加密
                made_by = (3 << 8) | 20
                ext_attr = ((0o40755 if is_dir else 0o100644) & 0xFFFF) << 16
                fh.write(struct.pack("<4s6H3L5H2L", b"PK\x01\x02", made_by, 20, flag, method,
                                     dtime, ddate, crc, csize, usize, len(name), extra_len, 0, 0, 0,
                                     ext_attr, offset) + name + (aes_extra if extra_len else b""))
            cd_size = fh.tell() - cd_start
            fh.write(struct.pack("<4s4H2LH", b"PK\x05\x06", 0, 0, len(central), len(central),
                                 cd_size, cd_start, 0))
    except Exception:
        # 失败或取消后不留截断的压缩包；运行前已存在的用户文件不动。
        preexisting = job.get("_preexisting") or set()
        if os.path.basename(out) not in preexisting:
            try:
                os.unlink(out)
            except OSError:
                pass
        raise
    return {"output": out, "format": "zip", "method": "raw-zip-aes(deflate)",
            "passwordEncoding": encoding, "count": len(entries)}

def _head_bytes(path, n=512):
    try:
        with open(path, "rb") as f:
            return f.read(n)
    except Exception:
        return b""


def is_gzip_tar(path):
    """gzip/bzip2/xz 流解压后是 tar 时为 True；只解前 512 字节。"""
    # 必须读满 6 字节：xz 魔数是 6 字节，只读 2 字节会让该分支永不成立。
    head = _head_bytes(path, 6)
    if head[:2] == b"\x1f\x8b":
        import gzip
        opener = gzip.open
    elif head[:3] == b"BZh":
        import bz2
        opener = bz2.open
    elif head[:6] == b"\xfd7zXZ\x00":
        import lzma
        opener = lzma.open
    else:
        return ""
    try:
        with opener(path, "rb") as f:
            inner = f.read(512)
    except Exception:
        return ""
    return "tar" if inner[257:262] == b"ustar" else ""


def detect_format(path):
    """按魔数（不看扩展名）返回规范化格式标签，未知返回空串；结果按 (大小, mtime) 缓存。"""
    try:
        st = os.stat(path)
        key = (st.st_size, st.st_mtime_ns)
        hit = _FORMAT_CACHE.get(path)
        if hit and hit[0] == key:
            return hit[1]
    except OSError:
        key = None
    fmt = _detect_format_uncached(path)
    if key is not None:
        if len(_FORMAT_CACHE) >= _FORMAT_CACHE_MAX:
            for old in list(_FORMAT_CACHE)[:_FORMAT_CACHE_MAX // 2]:
                _FORMAT_CACHE.pop(old, None)
        _FORMAT_CACHE[path] = (key, fmt)
    return fmt


def _detect_format_uncached(path):
    """真正执行魔数嗅探（无缓存版本）。"""
    head = _head_bytes(path, 512)
    if not head:
        return ""
    # ZIP 即使拼接在很长的前缀之后仍然是 ZIP（见 zip_prefix_offset）。
    if zip_prefix_offset(path) >= 0:
        return "zip"
    if head.startswith(b"7z\xbc\xaf\x27\x1c"):
        return "7z"
    # RAR 自解压包前面带 EXE 启动段时，标志不在文件头，要扫一小段才能识别。
    rar_offset = rar_prefix_offset(path)
    if rar_offset >= 0:
        with open(path, "rb") as f:
            f.seek(rar_offset)
            sig = f.read(8)
        return "rar5" if sig.startswith(b"Rar!\x1a\x07\x01") else "rar"
    if head.startswith(b"Rar!\x1a\x07\x00"):
        return "rar"
    if head.startswith((b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08")):
        return "zip"
    if head[257:262] == b"ustar":
        return "tar"
    if head[:2] == b"\x1f\x8b":
        return "tar.gz" if is_gzip_tar(path) == "tar" else "gzip"
    if head[:3] == b"BZh":
        return "tar.bz2" if is_gzip_tar(path) == "tar" else "bzip2"
    if head[:6] == b"\xfd7zXZ\x00":
        return "tar.xz" if is_gzip_tar(path) == "tar" else "xz"
    if head[:4] == b"\x28\xb5\x2f\xfd":
        return "zstd"
    if head.startswith(b"MSCF"):
        return "cab"
    try:
        with open(path, "rb") as f:
            f.seek(32769)
            if f.read(5) == b"CD001":
                return "iso"
    except Exception:
        pass
    return ""


def is_zip(path):
    """当文件根据魔数或已知的容器后缀判定为 ZIP 时为 True。"""
    if os.path.splitext(path)[1].lower() in (
        ".zip", ".jar", ".apk", ".docx", ".xlsx", ".pptx", ".odt", ".ods", ".odp", ".epub", ".whl"
    ):
        return True
    return detect_format(path) == "zip"


TAR_SUFFIXES = (".tar.gz", ".tar.bz2", ".tar.xz", ".tar.zst", ".tgz", ".tbz2", ".txz")
TAR_STREAMS = {"gz": "gzip", "bz2": "bzip2", "xz": "xz", "zst": "zstd", "zstd": "zstd"}


def tar_wrapper(path):
    """path 是 tar.gz 等单流文件时返回内层压缩器名：需展开两层才能列出/解压。"""
    # 魔数优先：没有后缀（或后缀有误导性）的文件仍然可能是 tar.gz。
    magic = is_gzip_tar(path)
    if magic == "tar":
        head = _head_bytes(path, 2)
        if head[:2] == b"\x1f\x8b":
            return "gzip"
        if head[:3] == b"BZh":
            return "bzip2"
        if head[:6] == b"\xfd7zXZ\x00":
            return "xz"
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
    """解析 l -slt 的输出为成员条目，只取分隔行之后的分块。"""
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
    # 按 7-Zip 的 D 属性标记目录，并把文件夹排在最前、赋予其下内容的总大小。
    for e in entries:
        attrs = e.get("Attributes", "") or ""
        e["Folder"] = bool(e.get("Folder") or attrs.lstrip().startswith("D") or
                           " D " in (" " + attrs + " "))
    folders = [e for e in entries if e["Folder"]]
    if folders:
        # 先索引文件路径，再用二分查找算「前缀下总和」，避免逐文件夹重扫的 O(n²)。
        import bisect
        pairs = sorted((x["Path"], int(float(x.get("Size", 0) or 0)))
                       for x in entries if not x["Folder"])
        paths = [p for p, _ in pairs]
        cumulative = [0]
        for _, size in pairs:
            cumulative.append(cumulative[-1] + size)
        for e in folders:
            prefix = e["Path"].rstrip("/") + "/"
            lo = bisect.bisect_left(paths, prefix)
            hi = bisect.bisect_right(paths, prefix + "\U0010ffff")
            under = cumulative[hi] - cumulative[lo]
            own = int(float(e.get("Size", 0) or 0))
            e["Size"] = max(own, under)
        entries.sort(key=lambda x: (not x["Folder"], x["Path"].lower()))
    return entries


# ----------> 任务管理 <---------

def sweep_jobs():
    """清理旧的已完成任务，使长时间运行的服务不会无限膨胀。"""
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
            "progress": 0, "log": collections.deque(maxlen=300), "error": None, "result": None,
            "proc": None, "procs": [], "cancelled": False,
            "queued": True, "started": time.time(), "finished": None,  # queued→False，worker 启动时改为 False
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
            "log": list(job["log"])[-60:], "error": job["error"], "result": job["result"],
            "cancelled": job.get("cancelled", False),
            "queued": job.get("queued", False),
            "started": job.get("started", 0),
            "elapsed": round((job.get("finished") or time.time()) - job.get("started", 0), 1),
            # 需要密码时置位，界面据此弹出输入框而不是显示一条错误。
            "needPassword": job.get("needPassword", False),
        }


def list_jobs():
    """所有保留任务的快照，最新的在前，供监控面板使用。"""
    with JOBS_LOCK:
        ids = list(JOBS)
    views = [job_view(jid) for jid in ids]
    views = [v for v in views if v]
    views.sort(key=lambda v: v.get("started", 0), reverse=True)
    return views


def worker(jid, fn, params):
    job = JOBS[jid]
    job["queued"] = False   # 空出了一个槽位；该任务现在真正开始运行
# 排队期间已被取消：不再启动子进程，覆盖“已出队但未开始”的竞态。
    if job.get("cancelled"):
        job["error"] = "任务已取消"
        job["done"] = True
        job["finished"] = time.time()
        job["proc"] = None
        job["procs"] = []
        return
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
        for tmp in job.pop("tempfiles", []):
            try:
                os.unlink(tmp)
            except OSError:
                pass


def submit_job(jid, fn, params):
    """将任务排队，并在并行槽位空闲时启动它。"""
    with PARALLEL_LOCK:
        _JOB_QUEUE.append((jid, fn, params))
        pump_jobs_locked()


def pump_jobs():
    with PARALLEL_LOCK:
        pump_jobs_locked()


def pump_jobs_locked():
    """启动队列中的任务，直到达到配置的并发上限。调用方持有 PARALLEL_LOCK。"""
    global _RUNNING
    limit = get_parallel()
    while _RUNNING < limit and _JOB_QUEUE:
        jid, fn, params = _JOB_QUEUE.popleft()
        _RUNNING += 1
        def run(_jid=jid, _fn=fn, _p=params):
            try:
                worker(_jid, _fn, _p)
            finally:
                global _RUNNING
                with PARALLEL_LOCK:
                    _RUNNING -= 1
                    pump_jobs_locked()   # 启动下一个等待中的任务
        threading.Thread(target=run, daemon=True).start()


def job_queue_info():
    with PARALLEL_LOCK:
        return {"max": get_parallel(), "running": _RUNNING,
                "queued": len(_JOB_QUEUE)}


# ----------> 操作 <---------

def zip_prefix_offset(path):
    """返回 ZIP 在文件中的起始偏移；按 (大小, mtime) 缓存，避免同一文件反复读尾部。"""
    try:
        st = os.stat(path)
        key = (st.st_size, st.st_mtime_ns)
        hit = _ZIP_PREFIX_CACHE.get(path)
        if hit and hit[0] == key:
            return hit[1]
    except OSError:
        key = None
    offset = _zip_prefix_offset_uncached(path)
    if key is not None:
        if len(_ZIP_PREFIX_CACHE) >= _ZIP_PREFIX_CACHE_MAX:
            for old in list(_ZIP_PREFIX_CACHE)[:_ZIP_PREFIX_CACHE_MAX // 2]:
                _ZIP_PREFIX_CACHE.pop(old, None)
        _ZIP_PREFIX_CACHE[path] = (key, offset)
    return offset


def _zip_prefix_offset_uncached(path):
    """真正执行 ZIP 前缀探测（无缓存版本）。"""
    try:
        with open(path, "rb") as f:
            f.seek(0, 2)
            size = f.tell()
            if size < 22:
                return -1
            tail = min(size, 65557)  # 64 KiB + EOCD 大小
            f.seek(size - tail)
            data = f.read()
            idx = data.rfind(b"PK\x05\x06")
            if idx < 0 or idx + 22 > len(data):
                return -1
            eocd_abs = size - tail + idx
            cd_size, cd_off = struct.unpack_from("<II", data, idx + 12)
            if cd_size == 0xFFFFFFFF or cd_off == 0xFFFFFFFF:  # ZIP64 —— 不处理
                return -1
            prefix = eocd_abs - cd_size - cd_off
            if prefix < 0 or prefix >= size:
                return -1
            f.seek(prefix)
            if f.read(4) not in (b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08"):
                return -1
            return prefix
    except Exception:
        return -1


def split_volume_parts(path):
    """返回 .001/.002… 分卷的有序路径；非数字分卷返回 None，缺号抛错。"""
    if not re.search(r"\.\d{3}$", path):
        return None
    base = path[:-4]                      # 去掉末尾的 .001
    directory = os.path.dirname(path) or "."
    stem = os.path.basename(base)
    try:
        names = os.listdir(directory)
    except OSError:
        return None
    parts = {}
    pattern = re.compile(r"^" + re.escape(stem) + r"\.(\d{3})$")
    for name in names:
        m = pattern.match(name)
        if m:
            parts[int(m.group(1))] = os.path.join(directory, name)
    if not parts:
        return None
    if len(parts) == 1 and 1 in parts:
        raise ValueError("分卷不完整：只找到第 001 卷，请把其余分卷放在同一目录后重试")
    expected = list(range(1, max(parts) + 1))
    missing = [n for n in expected if n not in parts]
    if missing:
        raise ValueError(
            "分卷不完整：缺少第 %s 卷（请确认所有分卷都在同一目录）。"
            % ("、".join("%03d" % n for n in missing[:10]),))
    return [parts[n] for n in expected]


def materialize_split_archive(path, job):
    """把数字分卷按序拼成临时归档，绕开 7-Zip 的续卷查找；临时文件由任务结束时清理。"""
    parts = split_volume_parts(path)
    if not parts:
        return path
    ext = os.path.splitext(path[:-4])[1] or ""
    fd, tmp = tempfile.mkstemp(prefix="YuZip-split-", suffix=ext)
    os.close(fd)
    try:
        with open(tmp, "wb") as dst:
            for part in parts:
                with open(part, "rb") as src:
                    while True:
                        if job.get("cancelled"):
                            raise RuntimeError("任务已取消")
                        chunk = src.read(1024 * 1024)
                        if not chunk:
                            break
                        dst.write(chunk)
        job.setdefault("tempfiles", []).append(tmp)
        log("合并 %d 个分卷到临时归档" % len(parts))
        return tmp
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _looks_like_split_failure(path, out):
    """判断 7-Zip 的失败输出是否像「找不到后续分卷」。"""
    if not split_volume_parts(path):
        return False
    lowered = (out or "").lower()
    return any(s in lowered for s in (
        "cannot open the file as", "can not open file as", "unexpected end of archive",
        "is not archive", "no such file", "can not open", "cannot open",
    ))


def _strip_archive_prefix(path, job, prefix, suffix, label):
    """把自解压包前面的启动程序剥掉，留下真正的归档供 7-Zip 读取。"""
    fd, tmp = tempfile.mkstemp(prefix="YuZip-sfx-", suffix=suffix)
    os.close(fd)
    try:
        size = os.path.getsize(path)
        with open(path, "rb") as src, open(tmp, "wb") as dst:
            src.seek(prefix)
            remaining = size - prefix
            while remaining > 0:
                if job.get("cancelled"):
                    raise RuntimeError("任务已取消")
                chunk = src.read(min(1024 * 1024, remaining))
                if not chunk:
                    break
                dst.write(chunk)
                remaining -= len(chunk)
        job.setdefault("tempfiles", []).append(tmp)
        log("prefixed %s: stripped %d bytes into %s" % (label, prefix, tmp))
        return tmp
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


# 带 EXE 启动段的自解压 RAR：标志出现在偏移 0x40000 附近，做一次有界扫描即可。
RAR_SIGNATURES = (b"Rar!\x1a\x07\x01\x00", b"Rar!\x1a\x07\x00")
RAR_PREFIX_SCAN_LIMIT = 4 * 1024 * 1024


def rar_prefix_offset(path):
    """返回 EXE 前缀之后 RAR 标志的偏移；文件开头就是 RAR 时返回 0。"""
    try:
        size = os.path.getsize(path)
        with open(path, "rb") as f:
            head = f.read(min(size, 64))
            if head.startswith(RAR_SIGNATURES):
                return 0
            # 刚才读了头部，回到文件开头再扫描，保证偏移从 0 算起。
            f.seek(0)
            # 只读前 4 MiB，分块滑动查找，避免把 600MB 文件全部读进内存。
            limit = min(size, RAR_PREFIX_SCAN_LIMIT)
            block = 1024 * 1024
            overlap = max(len(sig) for sig in RAR_SIGNATURES) - 1
            prev_tail = b""
            pos = 0
            while pos < limit:
                chunk = f.read(min(block, limit - pos))
                if not chunk:
                    break
                data = prev_tail + chunk
                base = pos - len(prev_tail)
                # RAR 4.x 与 5.x 签名长度不同，必须取所有签名里最靠前的命中，
                # 否则先查到的签名可能落在另一个签名之后，定位出靠后的假偏移。
                hits = [base + data.find(sig) for sig in RAR_SIGNATURES if data.find(sig) >= 0]
                if hits:
                    return min(hits)
                prev_tail = data[-overlap:]
                pos += len(chunk)
    except OSError:
        pass
    return -1


def sfx_archive_path(path, job):
    """统一处理 ZIP / RAR 自解压包：返回 7-Zip 能直接识别的归档路径和类型。"""
    fmt = detect_format(path)
    if fmt == "zip":
        if zip_prefix_offset(path) > 0:
            return _strip_archive_prefix(path, job, zip_prefix_offset(path), ".zip", "ZIP"), "zip"
        return path, ""
    if fmt in ("rar", "rar5"):
        offset = rar_prefix_offset(path)
        if offset > 0:
            return _strip_archive_prefix(path, job, offset, ".rar", fmt.upper()), fmt
        return path, ""
    return path, ""


def detect_mislabeled(path):
    """扩展名与真实格式不符时返回可展示的提示；带前缀的有效 ZIP 不算不符。"""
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
    # 真正的 ZIP（含带前缀的）永远不算格式不符，与扩展名和开头字节无关。
    if zip_prefix_offset(path) >= 0:
        return ""
    # 偏移 4 处的 ftyp = ISO BMFF（MP4/M4V/MOV/HEIC）。不是归档。
    if len(head) >= 12 and head[4:8] == b"ftyp":
        brand = head[8:12].decode("ascii", "replace").strip()
        label = {"isom": "MP4 视频", "mp41": "MP4 视频", "mp42": "MP4 视频",
                 "qt  ": "MOV 视频", "heic": "HEIC 图片"}.get(brand, "视频/媒体文件")
        return "这个文件其实是 %s（扩展名是 .%s，但内容是 %s 格式），不是压缩包，无法解压。" % (
            label, ext, brand or "MP4")
    magic_labels = [
        (b"\x89PNG\r\n\x1a\n", "PNG 图片"),
        (b"\xff\xd8\xff", "JPEG 图片"),
        (b"%PDF", "PDF 文档"),
    ]
    for sig, label in magic_labels:
        if head.startswith(sig) and label:
            return "这个文件其实是 %s（扩展名是 .%s），不是压缩包，无法解压。" % (label, ext)
    return ""


def probe_archive(path):
    """按文件头探测是否为可打开的压缩包；供打开文件与提交任务前校验。

    不依赖扩展名（这样无后缀文件也能正确识别）；无法识别时返回明确的中文提示，
    让界面阻止对普通文件的打开/解压操作。
    """
    path = safe_path(path, must_exist=True)
    if os.path.isdir(path):
        raise ValueError("这是一个文件夹，不是压缩包")
    fmt = detect_format(path)
    if not fmt:
        raise ValueError("无法识别该文件为压缩包（按文件头检测不是已知压缩格式），已中止操作")
    return {"path": path, "format": fmt, "zip": is_zip(path)}


def assert_archive(path):
    """打开/解压前的统一校验：非压缩包抛出可直接展示给用户的中文错误。"""
    if not detect_format(path):
        raise ValueError("无法识别该文件为压缩包（按文件头检测不是已知压缩格式），已中止操作")


def do_list(job, params):
    path = safe_path(params.get("path"), must_exist=True)
    uid = params.get("uid")
    if acl_denied(path, uid):
        raise ValueError("当前用户没有读取该文件的权限")
    assert_archive(path)
    mismatch = detect_mislabeled(path)
    if mismatch:
        raise ValueError(mismatch)
    codec = params.get("codepage") or ""
    lpassword = params.get("password") or ""
    auto_unlocked = False
    if not lpassword and params.get("useVault", False):
        # 默认不使用密码库：避免库里的错误密码被反复重试，只有前端传 useVault=True 才自动解锁。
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
        zpath, forced_type = sfx_archive_path(path, job)
        if forced_type:
            largs.insert(1, "-t%s" % forced_type)  # 剥离前缀后强制指定真实归档类型
        largs += ["--", zpath]
# 某些构建无法从首卷定位后续分卷：先把同目录分卷拼成临时归档再重试一次。
        rc, out = run7z(largs, job=job)
        if rc != 0 and _looks_like_split_failure(path, out):
            try:
                merged = materialize_split_archive(path, job)
            except ValueError as exc:
                raise ValueError(str(exc)) from None
            largs[-1] = merged
            rc, out = run7z(largs, job=job)
    lowered = (out or "").lower()
    if "enter password" in lowered or "wrong password" in lowered:
        if auto_unlocked:
            raise PasswordRequired("保存的密码打不开这个压缩包，请输入密码")
        raise PasswordRequired("该压缩包已加密（含文件名），需要密码才能列出内容")
    parsed = parse_7z_listing(out)
    if rc != 0 and not parsed:
        raise RuntimeError("7-Zip 无法读取压缩包（可能需要密码或分卷不完整）")
    entries = parsed
    # 7-Zip 无法解码的名称（7z/rar/tar 与 ZIP 同理）按所选代码页以文本回传。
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
        "zip": is_zip(path), "format": detect_format(path), "codepage": effective,
        "guessedCodepage": guessed,
        "suggestCodepage": bool(guessed),
        "output": out[-4000:],
        "autoUnlocked": auto_unlocked,
        "usedPassword": lpassword if auto_unlocked else "",
    }


def extract_zip_with_codec(job, path, dest, codec, members=None, overwrite=True,
                            auto_rename=False):
    """用 Python 解压旧式编码的 ZIP，并修复成员名称。"""
    os.makedirs(dest, exist_ok=True)
    wanted = None
    if members:
        # 界面可能传原始 7-Zip 名称（专用区字符）或修复后的名称，两者都接受。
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
                if auto_rename and os.path.exists(target):
                    # 自动重命名：另存成「名字_1」，磁盘上的同名文件不动。
                    target = unique_target(target)
                    job["log"].append("已改名写入 %s" % os.path.relpath(target, dest))
                elif not overwrite and os.path.exists(target):
                    skipped += 1
                    job["log"].append("跳过已存在 %s" % name)
                    continue
                with zf.open(zi) as src, open(target, "wb") as dst:
                    shutil.copyfileobj(src, dst, 1024 * 1024)
                # 只把真实文件计入数量，目录条目不算解压出来的文件。
                count += 1
            job["progress"] = min(99, int(idx * 100 / total))
            job["log"].append("解出 %s" % name)
    if members and not count and not skipped:
        # 选中的名字一个都没对上：报错而不是悄悄返回 0 个文件。
        raise RuntimeError(
            "没有匹配到选中的文件（文件名编码可能不对）。请在「文件名编码」里选择正确的编码后重新打开，再勾选解压。")
    return count, skipped


# --- WinZip AES 解压（按指定编码派生密码，7-Zip 无法处理） -----------------

# AES S-box（仅加密方向；纯 Python 回退实现使用）
_AES_SBOX = (
    0x63,0x7c,0x77,0x7b,0xf2,0x6b,0x6f,0xc5,0x30,0x01,0x67,0x2b,0xfe,0xd7,0xab,0x76,
    0xca,0x82,0xc9,0x7d,0xfa,0x59,0x47,0xf0,0xad,0xd4,0xa2,0xaf,0x9c,0xa4,0x72,0xc0,
    0xb7,0xfd,0x93,0x26,0x36,0x3f,0xf7,0xcc,0x34,0xa5,0xe5,0xf1,0x71,0xd8,0x31,0x15,
    0x04,0xc7,0x23,0xc3,0x18,0x96,0x05,0x9a,0x07,0x12,0x80,0xe2,0xeb,0x27,0xb2,0x75,
    0x09,0x83,0x2c,0x1a,0x1b,0x6e,0x5a,0xa0,0x52,0x3b,0xd6,0xb3,0x29,0xe3,0x2f,0x84,
    0x53,0xd1,0x00,0xed,0x20,0xfc,0xb1,0x5b,0x6a,0xcb,0xbe,0x39,0x4a,0x4c,0x58,0xcf,
    0xd0,0xef,0xaa,0xfb,0x43,0x4d,0x33,0x85,0x45,0xf9,0x02,0x7f,0x50,0x3c,0x9f,0xa8,
    0x51,0xa3,0x40,0x8f,0x92,0x9d,0x38,0xf5,0xbc,0xb6,0xda,0x21,0x10,0xff,0xf3,0xd2,
    0xcd,0x0c,0x13,0xec,0x5f,0x97,0x44,0x17,0xc4,0xa7,0x7e,0x3d,0x64,0x5d,0x19,0x73,
    0x60,0x81,0x4f,0xdc,0x22,0x2a,0x90,0x88,0x46,0xee,0xb8,0x14,0xde,0x5e,0x0b,0xdb,
    0xe0,0x32,0x3a,0x0a,0x49,0x06,0x24,0x5c,0xc2,0xd3,0xac,0x62,0x91,0x95,0xe4,0x79,
    0xe7,0xc8,0x37,0x6d,0x8d,0xd5,0x4e,0xa9,0x6c,0x56,0xf4,0xea,0x65,0x7a,0xae,0x08,
    0xba,0x78,0x25,0x2e,0x1c,0xa6,0xb4,0xc6,0xe8,0xdd,0x74,0x1f,0x4b,0xbd,0x8b,0x8a,
    0x70,0x3e,0xb5,0x66,0x48,0x03,0xf6,0x0e,0x61,0x35,0x57,0xb9,0x86,0xc1,0x1d,0x9e,
    0xe1,0xf8,0x98,0x11,0x69,0xd9,0x8e,0x94,0x9b,0x1e,0x87,0xe9,0xce,0x55,0x28,0xdf,
    0x8c,0xa1,0x89,0x0d,0xbf,0xe6,0x42,0x68,0x41,0x99,0x2d,0x0f,0xb0,0x54,0xbb,0x16,
)

def _xtime(x):
    """GF(2^8) 上乘 2。"""
    return ((x << 1) ^ 0x1b) & 0xff if x & 0x80 else (x << 1) & 0xff


def _aes256_expand_key(key):
    """AES-256 密钥扩展：60 个 4 字节字，14 轮。"""
    nk, nr = 8, 14
    w = [list(key[4 * i:4 * i + 4]) for i in range(nk)]
    rcon = 1
    for i in range(nk, 4 * (nr + 1)):
        t = list(w[i - 1])
        if i % nk == 0:
            t = [_AES_SBOX[b] for b in (t[1:] + t[:1])]
            t[0] ^= rcon
            rcon = _xtime(rcon)
        elif i % nk == 4:
            t = [_AES_SBOX[b] for b in t]
        w.append([w[i - nk][j] ^ t[j] for j in range(4)])
    return w


def _aes256_encrypt_block(w, block):
    """用扩展后的密钥加密单个 16 字节分组。"""
    s = list(block)

    def ark(rnd):
        for c in range(4):
            for r in range(4):
                s[r + 4 * c] ^= w[rnd * 4 + c][r]

    ark(0)
    for rnd in range(1, 14):
        for i in range(16):
            s[i] = _AES_SBOX[s[i]]
        for r, sh in ((1, 1), (2, 2), (3, 3)):
            t = [s[r + 4 * c] for c in range(4)]
            for c in range(4):
                s[r + 4 * c] = t[(c + sh) % 4]
        for c in range(4):
            i = 4 * c
            a0, a1, a2, a3 = s[i], s[i + 1], s[i + 2], s[i + 3]
            s[i]     = _xtime(a0) ^ (_xtime(a1) ^ a1) ^ a2 ^ a3
            s[i + 1] = a0 ^ _xtime(a1) ^ (_xtime(a2) ^ a2) ^ a3
            s[i + 2] = a0 ^ a1 ^ _xtime(a2) ^ (_xtime(a3) ^ a3)
            s[i + 3] = (_xtime(a0) ^ a0) ^ a1 ^ a2 ^ _xtime(a3)
        ark(rnd)
    for i in range(16):
        s[i] = _AES_SBOX[s[i]]
    for r, sh in ((1, 1), (2, 2), (3, 3)):
        t = [s[r + 4 * c] for c in range(4)]
        for c in range(4):
            s[r + 4 * c] = t[(c + sh) % 4]
    ark(14)
    return bytes(s)


_OPENSSL_CACHE = [None]


def _find_openssl():
    if _OPENSSL_CACHE[0] is None:
        _OPENSSL_CACHE[0] = shutil.which("openssl") or ""
    return _OPENSSL_CACHE[0] or None


class _EvpAes:
    """用 ctypes 调 libcrypto 的 EVP 做 AES-256-ECB，优先用当前进程内已加载的符号。"""

    _LIB_NAMES = (
        None,                    # 当前进程（内置 runtime 的静态 OpenSSL）
        "libcrypto.so.3", "libcrypto.so.1.1", "libcrypto.so",
        "libcrypto.dylib", "libcrypto.3.dylib", "libcrypto.1.1.dylib",
    )

    def __init__(self, lib):
        self.lib = lib
        self._ctx_new = lib.EVP_CIPHER_CTX_new
        self._ctx_free = lib.EVP_CIPHER_CTX_free
        self._cipher = lib.EVP_aes_256_ecb
        self._init = lib.EVP_EncryptInit_ex
        self._pad = lib.EVP_CIPHER_CTX_set_padding
        self._update = lib.EVP_EncryptUpdate
        self._final = lib.EVP_EncryptFinal_ex
        self._ctx_new.restype = ctypes.c_void_p
        self._ctx_free.argtypes = [ctypes.c_void_p]
        self._cipher.restype = ctypes.c_void_p
        self._init.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p,
                               ctypes.c_char_p, ctypes.c_void_p]
        self._pad.argtypes = [ctypes.c_void_p, ctypes.c_int]
        self._update.argtypes = [ctypes.c_void_p, ctypes.c_void_p,
                                 ctypes.POINTER(ctypes.c_int), ctypes.c_void_p,
                                 ctypes.c_int]
        self._final.argtypes = [ctypes.c_void_p, ctypes.c_void_p,
                                ctypes.POINTER(ctypes.c_int)]

    def encrypt(self, key, data):
        ctx = self._ctx_new()
        if not ctx:
            raise RuntimeError("EVP_CIPHER_CTX_new failed")
        try:
            # 输出缓冲留出整块余量；禁用填充后输出长度必定等于输入长度。
            out = ctypes.create_string_buffer(len(data) + 16)
            n1 = ctypes.c_int(0)
            n2 = ctypes.c_int(0)
            if self._init(ctx, self._cipher(), None, key, None) != 1:
                raise RuntimeError("EVP_EncryptInit_ex failed")
            self._pad(ctx, 0)
            self._update(ctx, out, ctypes.byref(n1), data, len(data))
            self._final(ctx, ctypes.byref(out, n1.value), ctypes.byref(n2))
# 个别 OpenSSL 构建会忽略 set_padding(0) 补一个 PKCS#7 整块；ECB 分组独立，丢掉即可。
            return out.raw[:len(data)]
        finally:
            self._ctx_free(ctx)


def _load_evp_aes():
    """尝试加载一个可用的 EVP 实现；失败时返回 None 并记住失败。"""
    global _EVP_AES, _EVP_AES_FAILED
    if _EVP_AES is not None or _EVP_AES_FAILED:
        return _EVP_AES
    for name in _EvpAes._LIB_NAMES:
        try:
            lib = ctypes.CDLL(name, mode=ctypes.RTLD_GLOBAL) if name else ctypes.CDLL(None)
            _EVP_AES = _EvpAes(lib)
            return _EVP_AES
        except Exception:
            continue
    _EVP_AES_FAILED = True
    return None


def _aes_ecb_encrypt(key, data):
    """AES-256-ECB 加密（长度须为 16 的倍数）；pycryptodome → EVP → openssl → 纯 Python 逐级降级。"""
    if _PyCryptoAES is not None:
        cipher = _AES_ECB_CACHE.get(key)
        if cipher is None:
            cipher = _PyCryptoAES.new(key, _PyCryptoAES.MODE_ECB)
            if len(_AES_ECB_CACHE) >= _AES_ECB_CACHE_MAX:
                _AES_ECB_CACHE.clear()
            _AES_ECB_CACHE[key] = cipher
        return cipher.encrypt(data)
    evp = _load_evp_aes()
    if evp is not None:
        try:
            return evp.encrypt(key, data)
        except Exception:
            # 某些平台的 EVP 版本可能不兼容；标记失败并永久回退，避免反复抛错。
            global _EVP_AES_FAILED
            _EVP_AES_FAILED = True
    openssl = _find_openssl()
    if openssl:
        try:
            r = subprocess.run([openssl, "enc", "-aes-256-ecb", "-K", key.hex(), "-nopad"],
                               input=data, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                               timeout=120)
            if r.returncode == 0 and len(r.stdout) == len(data):
                return r.stdout
        except Exception:
            pass
    w = _aes256_expand_key(key)
    out = bytearray(len(data))
    for off in range(0, len(data), 16):
        out[off:off + 16] = _aes256_encrypt_block(w, data[off:off + 16])
    return bytes(out)


class _AES_CTR:
    """WinZip AES 的 CTR：16 字节小端计数器，从 1 开始逐块递增。"""

    CHUNK_BLOCKS = 16384  # 每次生成 256 KiB 密钥流：有 AES-NI 时够快，软回退时保留上一块即可续解

    def __init__(self, key):
        self.key = key
        self.block = 0
        self.buf = b""

    def decrypt(self, data):
        out = bytearray(len(data))
        pos = 0
        while pos < len(data):
            if not self.buf:
                n = self.CHUNK_BLOCKS
                counters = b"".join(
                    (self.block + i + 1).to_bytes(16, "little") for i in range(n))
                self.buf = _aes_ecb_encrypt(self.key, counters)
                self.block += n
            take = min(len(self.buf), len(data) - pos)
            chunk = data[pos:pos + take]
            # 大整数一次异或整块，比逐字节生成器快一个数量级，且结果完全一致。
            xored = int.from_bytes(chunk, "big") ^ int.from_bytes(self.buf[:take], "big")
            out[pos:pos + take] = xored.to_bytes(take, "big")
            self.buf = self.buf[take:]
            pos += take
        return bytes(out)


def _parse_aes_extra(extra):
    """解析 AES 扩展字段 0x9901，返回 (strength, actual_method)。"""
    i = 0
    while i + 4 <= len(extra):
        hid, sz = struct.unpack_from("<HH", extra, i)
        if hid == 0x9901 and sz >= 7:
            d = extra[i + 4:i + 4 + sz]
            return d[4], struct.unpack_from("<H", d, 5)[0]
        i += 4 + sz
    return None


def extract_zip_aes(job, path, dest, password, encoding, members=None, overwrite=True,
                    codec="", auto_rename=False):
    """自行实现 WinZip AES 解密：7-Zip 的 -p 只按 UTF-8 处理密码。"""
    try:
        pwbytes = password.encode(encoding)
    except (UnicodeEncodeError, LookupError):
        raise ValueError("密码编码 %s 无效或无法表示输入的密码" % encoding)
    name_codec = codec or encoding
    os.makedirs(dest, exist_ok=True)
    wanted = set()
    if members:
        for m in members:
            wanted.add(m)
            wanted.add(fix_name(m, name_codec, from_bytes=True))
    count, skipped = 0, 0
    chunk = 1024 * 1024
    with open(path, "rb") as f:
        with zipfile.ZipFile(f) as zf:
            infos = zf.infolist()
            total = len(infos) or 1
            for idx, zi in enumerate(infos):
                if job.get("cancelled"):
                    raise RuntimeError("任务已取消")
                f.seek(zi.header_offset)
                hdr = f.read(30)
                if len(hdr) < 30 or hdr[:4] != b"PK\x03\x04":
                    raise RuntimeError("成员 %s 的局部头损坏" % zi.filename)
                _, _, flag, method, _, _, crc, csize, usize, nl, el = struct.unpack(
                    "<4s5H3L2H", hdr)
                nb = f.read(nl)
                extra = f.read(el)
                # 名称字节可能本身是 UTF-8（未置 0x800 标志），也可能是旧式代码页。
                if flag & 0x800:
                    name = nb.decode("utf-8", "replace")
                else:
                    try:
                        name = nb.decode("utf-8")
                    except UnicodeDecodeError:
                        try:
                            name = nb.decode(name_codec)
                        except (UnicodeDecodeError, LookupError):
                            name = nb.decode("latin-1")
                if wanted and not (zi.filename in wanted or name in wanted
                                   or name.replace("\\", "/") in wanted):
                    continue
                target = safe_join(dest, name)
                if zi.is_dir():
                    # 目录条目不属于解出来的文件，不计数。
                    os.makedirs(target, exist_ok=True)
                    continue
                os.makedirs(os.path.dirname(target), exist_ok=True)
                if auto_rename and os.path.exists(target):
                    # 自动重命名：另存成「名字_1」，磁盘上的同名文件不动。
                    target = unique_target(target)
                    job["log"].append("已改名写入 %s" % os.path.relpath(target, dest))
                elif not overwrite and os.path.exists(target):
                    skipped += 1
                    job["log"].append("跳过已存在 %s" % name)
                    continue
                aes = _parse_aes_extra(extra) if (flag & 1) and method == 99 else None
                if aes is None:
                    if flag & 1:
                        raise RuntimeError(
                            "成员 %s 使用非 AES 加密，请改用默认编码解密" % name)
                    with zf.open(zi) as src, open(target, "wb") as dst:
                        shutil.copyfileobj(src, dst, chunk)
                    count += 1
                else:
                    strength, actual_method = aes
                    if strength != 3:
                        raise RuntimeError(
                            "成员 %s 的 AES 强度不受支持（strength=%d）" % (name, strength))
                    if actual_method != 8:
                        raise RuntimeError(
                            "成员 %s 的压缩方式不受支持（method=%d）" % (name, actual_method))
                    if csize < 28:
                        raise RuntimeError("成员 %s 的加密数据过短" % name)
                    salt = f.read(16)
                    verifier = f.read(2)
                    derived = hashlib.pbkdf2_hmac("sha1", pwbytes, salt, 1000, 66)
                    if derived[64:66] != verifier:
                        raise PasswordRequired(
                            "密码错误（按 %s 编码派生），请确认密码和编码" % encoding)
                    key, mac = derived[:32], derived[32:64]
                    ctr = _AES_CTR(key)
                    hm = hmac.new(mac, digestmod=hashlib.sha1)
                    dec = zlib.decompressobj(-15)
                    crc_calc, written = 0, 0
                    remaining = csize - 28
                    # 先解到同目录的临时文件，等 HMAC 和 CRC 全部校验通过后再原子替换目标。
                    # 否则校验失败时目标已被写成部分明文：覆盖模式下会毁掉用户原有的同名文件。
                    target_dir = os.path.dirname(target) or "."
                    fd, tmp_target = tempfile.mkstemp(prefix=".YuZip-aes-", dir=target_dir)
                    try:
                        with os.fdopen(fd, "wb") as dst:
                            while remaining > 0:
                                n = min(chunk, remaining)
                                block = f.read(n)
                                if len(block) != n:
                                    raise RuntimeError("成员 %s 数据不完整" % name)
                                # HMAC 覆盖密文（不是解密后的明文），这是 WinZip AES 的规定。
                                hm.update(block)
                                plain_ct = ctr.decrypt(block)
                                out = dec.decompress(plain_ct)
                                if out:
                                    dst.write(out)
                                    crc_calc = zlib.crc32(out, crc_calc)
                                    written += len(out)
                                remaining -= n
                            tail = dec.flush()
                            if tail:
                                dst.write(tail)
                                crc_calc = zlib.crc32(tail, crc_calc)
                                written += len(tail)
                            auth = f.read(10)
                            if len(auth) != 10 or hm.digest()[:10] != auth:
                                raise RuntimeError("成员 %s 的 HMAC 校验失败（数据可能损坏）" % name)
                        if written != usize or (crc_calc & 0xffffffff) != crc:
                            raise RuntimeError("成员 %s 的大小或 CRC 校验失败" % name)
                        os.replace(tmp_target, target)
                    except Exception:
                        # 校验失败或写入中断：丢掉临时文件，目标文件保持原样。
                        try:
                            os.unlink(tmp_target)
                        except OSError:
                            pass
                        raise
                    count += 1
                job["progress"] = min(99, int((idx + 1) * 100 / total))
                job["log"].append("解出 %s" % name)
    if members and not count and not skipped:
        raise RuntimeError(
            "没有匹配到选中的文件（文件名编码可能不对）。请在「文件名编码」里选择正确的编码后重新打开，再勾选解压。")
    return count, skipped


def zip_needs_codepage(path, password=""):
    """ZIP 里有未置 UTF-8 标志、按 UTF-8 解不开的名称时为 True。"""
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
    """通过把外层流展开为 tar 来列出 foo.tar.gz 的成员。"""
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
    p2.wait()
    p1.wait()
    job["proc"] = None
    if job.get("cancelled"):
        raise RuntimeError("任务已取消")
    return "\n".join(lines)


def extract_tar_stream(job, path, dest, members, overwrite, threads, password, codec="",
                       existing=None, auto_rename=False):
    """解压 tar.gz 等单流归档；指定成员时先展开到临时目录再移动。"""
    # 只有在「按成员解压」时才需要中间落地，这条路径不支持密码；
    # 解压整个流时密码对 tar 流本就无意义，不应因为会话里有残留密码就误拒绝。
    if password and members:
        raise ValueError("%s 不支持带密码按成员解压，请先解压整个流或改用 7z/zip" % os.path.basename(path))
    p1 = subprocess.Popen([SEVENZ, "x", "-y", "-so", path], stdin=subprocess.DEVNULL,
                          stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    if members:
        staged = tempfile.mkdtemp(prefix="YuZip-tar-")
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
        # 磁盘上的暂存名是原始字节，用同样方式规范化所选名称才能匹配。
        wanted = set()
        for m in members:
            normalized = m.replace("\\", "/")
            # 只去掉开头一个 ./：lstrip(./) 会把 .hidden 变成 hidden。
            if normalized.startswith("./"):
                normalized = normalized[2:]
            normalized = normalized.lstrip("/")
            wanted.add(normalized)
            pua = pua_escape(m).replace("\\", "/")
            if pua.startswith("./"):
                pua = pua[2:]
            wanted.add(pua.lstrip("/"))
        count = 0
        skipped = 0
        try:
            for root, _dirs, files in os.walk(staged):
                for fn in files:
                    src = os.path.join(root, fn)
                    rel = os.path.relpath(src, staged).replace(os.sep, "/")
                    if rel not in wanted:
                        continue
                    target = safe_join(dest, rel)
                    os.makedirs(os.path.dirname(target), exist_ok=True)
                    if auto_rename and os.path.exists(target):
                        # 自动重命名：另存成「名字_1」，磁盘上的同名文件不动。
                        target = unique_target(target)
                    elif not overwrite and os.path.exists(target):
                        skipped += 1
                        continue
                    shutil.move(src, target)
                    count += 1
        finally:
            shutil.rmtree(staged, ignore_errors=True)
        if not count and not skipped:
            # 选中的名字在归档里一个都没对上，不能悄悄报成功。
            raise RuntimeError(
                "没有匹配到选中的文件（文件名编码可能不对）。请在「文件名编码」里选择正确的编码后重新打开，再勾选解压。")
        result = {"dest": dest, "method": "7zzs-tar-stream", "files": count}
        if skipped:
            result["skipped"] = skipped
            if not count:
                result["note"] = "目标目录里已存在同名文件，已全部跳过；如需替换请勾选「覆盖已存在文件」"
        return result

    # 管道式的 -aos 对 tar 流不起作用，这里只按实际写出来核对，不参与「已存在跳过」判断。
    tar_before = _snapshot_entries(dest)
    args = ["x", "-si", "-ttar", "-y", "-o%s" % dest,
            "-mmt=%d" % threads if threads else "-mmt=on"]
    if auto_rename:
        args.append("-aou")   # 同名文件另存成「名字_1」，原文件不动
    elif not overwrite:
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
    # tar 流的 -aos 实际不生效（同名文件照样重写），因此按「覆盖」语义核对：
    # 磁盘状态看不出变化时，以 7-Zip 自己统计的写入数为准。
    files_written, note = _written_stats(out, dest, tar_before, True)
    renamed, used = repair_extracted_names(dest, codec, existing)
    result = {"dest": dest, "files": files_written, "method": "7zzs-tar-stream", "output": out[-4000:]}
    notes = []
    if note:
        notes.append(note)
    if auto_rename:
        auto_note = _auto_rename_note(tar_before, dest)
        if auto_note:
            notes.append(auto_note)
    if renamed:
        result["renamed"] = renamed
        result["filenameEncoding"] = used
        notes.append("文件名非 UTF-8，已按 %s 还原 %d 个名称" % (used.upper(), renamed))
    if notes:
        result["note"] = "；".join(notes)
    return result


def _auto_rename_note(before, dest):
    """统计这次解压里因同名冲突被自动改名的文件数。

    改名后的名字形如「名字_1」，它在解压前并不存在、又能对应上一个原本就存在的
    同名文件，据此识别；纯属事后核对，不参与解压流程。
    """
    files_before = set(before[0])
    files_after = _snapshot_entries(dest)[0]
    renamed = 0
    for path in files_after:
        if path in files_before:
            continue
        folder, name = os.path.split(path)
        stem, ext = os.path.splitext(name)
        matched = re.match(rb"^(.*)_[0-9]+$", stem)
        if not matched:
            continue
        if os.path.join(folder, matched.group(1) + ext) in files_before:
            renamed += 1
    if not renamed:
        return ""
    return "已自动重命名 %d 个同名文件，原有文件保持不变" % renamed


def _snapshot_entries(root):
    """记录目录树里每个条目的状态：文件记 (大小, 修改时间)，目录单独成集。

    以字节路径为键，避免非 UTF-8 成员名在快照和比对时丢失精度。
    """
    files, dirs = {}, set()
    if not os.path.isdir(root):
        return files, dirs
    for dirpath, dirnames, filenames in os.walk(root.encode()):
        for name in dirnames:
            dirs.add(os.path.join(dirpath, name))
        for name in filenames:
            full = os.path.join(dirpath, name)
            try:
                info = os.stat(full)
            except OSError:
                continue
            files[full] = (info.st_size, info.st_mtime_ns)
    return files, dirs


def _snapshot_paths(root):
    """记录目录树里所有已存在的绝对路径（字节形式），用于区分本次解压的新文件。"""
    files, dirs = _snapshot_entries(root)
    return set(files) | dirs


def _reported_files(out):
    """取 7-Zip 自己统计的「Files: N」，没有该行时返回 None。"""
    found = re.findall(r"^\s*Files:\s*(\d+)\s*$", out or "", re.M)
    return int(found[-1]) if found else None


def _already_present(dest, members, codec=""):
    """统计选中的成员里，目标路径在解压前就已存在于磁盘上的数量。

    用于区分「-aos 跳过了已存在的文件」与「成员名根本对不上」：
    两种情况 7-Zip 都只输出一句 No files to process。
    成员名可能是界面修复后的名字，也可能是原始字节，逐个写法都试一遍。
    """
    hit = 0
    for name in members or []:
        candidates = [name, pua_escape(name), fix_name(name, codec)]
        found = False
        for cand in candidates:
            try:
                target = safe_join(dest, cand)
            except (ValueError, OSError):
                continue
            if os.path.exists(target):
                found = True
                break
        if found:
            hit += 1
    return hit


def _written_stats(out, dest, before, overwrite, members=None, already=0):
    """核对这次解压是否真的写出了内容，返回 (文件数, 提示语)。

    7-Zip 在「一个文件都没写出来」时同样返回 0：成员名不匹配、压缩包为空、
    或未开启覆盖时被 -aos 全部跳过。只看退出码会把这种情况报成功，
    所以这里按输出目录的实际变化核对，真正没产出就报失败。
    """
    files_before, dirs_before = before
    files_after, dirs_after = _snapshot_entries(dest)
    # 新出现或 (大小, 修改时间) 变了的文件才算本次写出，覆盖同名文件也计入。
    written = sum(1 for path, state in files_after.items()
                  if files_before.get(path) != state)
    new_dirs = len(dirs_after - dirs_before)
    if written:
        return written, ""
    reported = _reported_files(out)
    # 7-Zip 对「一个文件都没处理」的两种情形给的措辞不同：
    # 归档里没有可处理项（空包、成员名对不上）会打印 No files to process；
    # 而被 -aos 跳过时只有 Files: 0。据此区分「跳过」与「根本没解出东西」。
    no_match = "no files to process" in (out or "").lower()
    if overwrite and reported:
        # 覆盖模式下 7-Zip 会还原归档里的修改时间，与解压前的状态一模一样，
        # 磁盘比对看不出变化；此时以它自己统计的写入数为准。
        return reported, ""
    if overwrite and reported is None and "everything is ok" in (out or "").lower():
        # 少数名称（例如带反斜杠的条目）7-Zip 不打印 Files 行，但确实处理了内容；
        # 磁盘状态又与解压前一致，说明写回的字节没变。数量未知时不要谎报 0 个。
        return None, "7-Zip 未报告文件数量"
    if members:
        # 选中的成员若本来就都在目标目录里，-aos 全跳过属于正常完成；
        # 否则就是名字没对上，不能报成功。
        if not overwrite and already >= len(members):
            return 0, "目标目录里已存在同名文件，已全部跳过；如需替换请勾选「覆盖已存在文件」"
        raise RuntimeError(
            "没有匹配到选中的文件（文件名编码可能不对）。请在「文件名编码」里选择正确的编码后重新打开，再勾选解压。")
    if new_dirs:
        return 0, "解压完成，但压缩包内只有空文件夹，没有文件"
    if not overwrite and reported is not None and not no_match and files_before:
        return 0, "目标目录里已存在同名文件，已全部跳过；如需替换请勾选「覆盖已存在文件」"
    raise RuntimeError(
        "解压失败：没有解出任何文件。若目标目录里已有同名文件，请勾选「覆盖已存在文件」"
        "或「自动重命名」后重试；若压缩包为空或已损坏，请检查文件是否完整。")


def _raw_name_entries(root, exclude=None):
    """生成 (目录, 磁盘名, 原始字节名)；兼容 7-Zip 26.x 直接透传与旧版 PUA 两种写法。"""
    for dirpath, dirnames, filenames in os.walk(root.encode(), topdown=False):
        for name in list(dirnames) + list(filenames):
            if exclude and os.path.join(dirpath, name) in exclude:
                continue
            try:
                text = name.decode("utf-8")
            except UnicodeDecodeError:
                yield dirpath, name, name          # 原始字节（26.x）
                continue
            if any(0xEF00 <= ord(ch) <= 0xEFFF for ch in text):
                yield dirpath, name, name_to_bytes(text)  # PUA 转义（旧版本）


def repair_extracted_names(dest, codec="", existing=None):
    """把 7-Zip 写出的原始字节名解码后重命名；只处理本次解压新增的文件。"""
    found = list(_raw_name_entries(dest, existing))
    if not found:
        return 0, ""

    if not codec or codec.lower() in ("utf-8", "utf8", "auto"):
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
        # 即使归档中存储了斜杠或 ".."，也不要越出 dest。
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
    """把界面上的成员名还原成归档里存储的原始字节，供 7-Zip 按字节匹配。"""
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
    if acl_denied(path, uid):
        raise ValueError("当前用户没有读取该压缩包的权限")
    assert_archive(path)
    mismatch = detect_mislabeled(path)
    if mismatch:
        raise ValueError(mismatch)
    # 带长前缀的自解压 ZIP/RAR，7-Zip 无法自动识别，改为对切出的干净副本操作。
    zpath, forced_type = sfx_archive_path(path, job)

    dest_arg = (params.get("dest") or "").strip()
    if dest_arg:
        dest = safe_path(dest_arg)
    else:
        # 默认：在压缩包所在目录内创建一个以压缩包命名的文件夹。
        # 去掉整个复合后缀，使 foo.tar.gz 变成 foo 而不是 foo.tar。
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
    if acl_denied(parent, uid, "write"):
        raise ValueError("当前用户没有写入目标目录的权限")

    # 目标位置被一个同名「文件」占着时，os.makedirs(exist_ok=True) 会直接抛 FileExistsError，
    # 勾不勾「自动重命名」都轮不到 7-Zip 处理。这里统一换一个不冲突的文件夹名（树树 → 树树_1），
    # 不动用户已有的那个文件——覆盖模式也不能把它删了来腾位置。
    if os.path.exists(dest) and not os.path.isdir(dest):
        # 候选名是目录时直接用：解进已存在的目录是正常流程（跳过/改名规则照旧）。
        folder, name = os.path.split(dest)
        stem, ext = os.path.splitext(name)
        number = 1
        new_dest = dest
        while True:
            candidate = os.path.join(folder, "%s_%d%s" % (stem, number, ext))
            if not os.path.exists(candidate) or os.path.isdir(candidate):
                new_dest = candidate
                break
            number += 1
        if new_dest != dest:
            job["log"].append("目标位置已被同名文件占用，改存到 %s" % new_dest)
            dest = new_dest
            parent = os.path.dirname(dest) or dest
            if acl_denied(parent, uid, "write"):
                raise ValueError("当前用户没有写入目标目录的权限")

    codec = params.get("codepage") or ""
    password = params.get("password") or ""
    pwd_encoding = params.get("passwordEncoding") or ""
    if not password and params.get("useVault", False):
        # 与列表一致：默认不自动使用密码库，防止反复用库中的错误密码解压。
        saved = vault_unlock(uid, path)
        if saved:
            password = saved
    overwrite = bool(params.get("overwrite"))
    auto_rename = bool(params.get("autoRename"))
    threads = params.get("threads")
    try:
        threads = int(threads) if threads not in (None, "", 0, "0") else 0
    except (TypeError, ValueError):
        threads = 0
    members = params.get("members") or None
    if members and not isinstance(members, list):
        raise ValueError("members 必须是数组")
    # 先记录目标目录原有文件：乱码修复只处理本次新增的，核对产出也以它作基线。
    before_state = _snapshot_entries(dest)
    existing_before = set(before_state[0]) | before_state[1]
    # 选中成员时先记住哪些目标文件本来就在，用于区分「跳过已存在」与「名称对不上」。
    already = _already_present(dest, members, codec) if members else 0
    os.makedirs(dest, exist_ok=True)

    # 部分 7-Zip 构建从首卷定位后续分卷时会中途失败，数字分卷统一先拼成完整归档再解压。
    if split_volume_parts(path):
        zpath = materialize_split_archive(path, job)

    # 非 UTF-8 密码编码：7-Zip 的 -p 只按 UTF-8 处理，改由自己派生密钥（须在代码页探测之前）。
    if (password and pwd_encoding
            and pwd_encoding.lower() not in ("utf-8", "utf8", "auto")
            and is_zip(zpath)):
        count, skipped = extract_zip_aes(
            job, zpath, dest, password, pwd_encoding, members, overwrite, codec,
            auto_rename)
        result = {"dest": dest, "files": count, "skipped": skipped,
                  "method": "zipfile-aes", "passwordEncoding": pwd_encoding}
        if codec and codec.lower() not in ("utf-8", "utf8", "auto"):
            result["filenameEncoding"] = codec
        notes = []
        if auto_rename:
            auto_note = _auto_rename_note(before_state, dest)
            if auto_note:
                notes.append(auto_note)
        if not count and skipped:
            notes.append("目标目录里已存在同名文件，已全部跳过；如需替换请勾选「覆盖已存在文件」")
        if notes:
            result["note"] = "；".join(notes)
        return result

    # 旧式代码页修复路径：仅限 ZIP，且无密码（zipfile 无法解密）。
    auto_cp = False
    if not codec and not password and zip_needs_codepage(zpath, password):
        # 未选代码页但 7-Zip 输出乱码时猜 GBK（中文 ZIP 的绝大多数情况），并告知用户。
        codec, auto_cp = "gbk", True
    if codec and is_zip(path) and not password and codec.lower() not in ("utf-8", "utf8", "auto"):
        count, skipped = extract_zip_with_codec(job, zpath, dest, codec, members, overwrite,
                                                auto_rename)
        result = {"dest": dest, "files": count, "skipped": skipped, "method": "zipfile-codepage",
                  "filenameEncoding": codec}
        notes = []
        if auto_cp:
            notes.append("文件名非 UTF-8，已自动按 GBK 还原；若不是中文乱码，请手动选择正确编码后重试")
        if auto_rename:
            auto_note = _auto_rename_note(before_state, dest)
            if auto_note:
                notes.append(auto_note)
        if not count and skipped:
            notes.append("目标目录里已存在同名文件，已全部跳过；如需替换请勾选「覆盖已存在文件」")
        if notes:
            result["note"] = "；".join(notes)
        return result

    wrapper = tar_wrapper(path)
    if wrapper:
        return extract_tar_stream(job, path, dest, members, overwrite, threads, password, codec,
                                  existing_before, auto_rename)

    args = ["x", "-mmt=%d" % threads if threads else "-mmt=on", "-o%s" % dest]
    if password:
        args.append("-p%s" % password)
    if auto_rename:
        args.append("-aou")  # 同名文件另存成「名字_1」，原文件不动
    elif not overwrite:
        args.append("-aos")  # 跳过磁盘上已存在的文件
    if forced_type:
        args.insert(1, "-t%s" % forced_type)  # 剥离前缀后强制指定真实归档类型
# 只用一个 --：其后第一个文件名是归档本身，成员过滤器跟在后面。
    args += ["--", zpath]
    if members:
        args += member_filters(members, codec)
    rc, out = run7z(args, job=job)
    if rc != 0:
        lowered = (out or "").lower()
        if "wrong password" in lowered or "enter password" in lowered or "data error" in lowered:
            raise PasswordRequired("密码错误或压缩包已损坏，请检查密码后重试")
        raise RuntimeError("解压失败（退出码 %d）。若因文件名乱码，请在列表中切换编码后重试；若因加密请填写密码。" % rc)
    # 7-Zip 对「一个文件都没写出来」同样返回 0，必须按目标目录的实际变化核对，
    # 否则会把没解出任何东西的任务报成成功。
    files_written, note = _written_stats(out, dest, before_state, overwrite, members, already)
    renamed, used = repair_extracted_names(dest, codec, existing_before)
    result = {"dest": dest, "files": files_written, "method": "7zzs", "output": out[-4000:]}
    notes = []
    if note:
        notes.append(note)
    if auto_rename:
        auto_note = _auto_rename_note(before_state, dest)
        if auto_note:
            notes.append(auto_note)
    if renamed:
        result["renamed"] = renamed
        result["filenameEncoding"] = used
        notes.append("文件名非 UTF-8，已按 %s 还原 %d 个名称" % (used.upper(), renamed))
    if notes:
        result["note"] = "；".join(notes)
    return result


def _drop_partial(out, created=None):
    """删掉本任务写了一半的归档与分卷；created 中的用户既有文件绝不删除。"""
    base = os.path.basename(out)
    directory = os.path.dirname(out) or "."
    created = created or set()
    targets = [base]
    try:
        for name in os.listdir(directory):
            if name.startswith(base + ".") and name[len(base) + 1:].isdigit():
                targets.append(name)
    except OSError:
        pass
    for name in targets:
        if name in created:
            continue
        try:
            os.unlink(os.path.join(directory, name))
        except OSError:
            pass


def count_volumes(out):
    """为 `out` 生成的分卷数量（未分卷时为 0）。"""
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


def _first_volume(out):
    """分卷压缩时 7-Zip 实际写的是 out.001；返回真正会先被创建的那个路径。"""
    first = out + ".001"
    return first if os.path.exists(first) else out


def _unique_out_target(out):
    """给冲突的输出名找一个不占用的新名字。

    分卷时磁盘上只有 out.001，out 本身并不存在，
    所以不能直接用 unique_target（它只看 out），要连分卷一起判断。
    """
    if not os.path.exists(_first_volume(out)):
        return out
    folder, name = os.path.split(out)
    stem, ext = os.path.splitext(name)
    number = 1
    while True:
        candidate = os.path.join(folder, "%s_%d%s" % (stem, number, ext))
        if not os.path.exists(_first_volume(candidate)):
            return candidate
        number += 1


def _resolve_out_conflict(out, overwrite, auto_rename):
    """处理输出文件（含旧分卷）已存在的情况。

    未勾选「覆盖已有文件」时直接拒绝，绝不悄悄替换用户文件；
    勾了「自动重命名」则换一个不冲突的名字并返回一句说明。
    """
    if not os.path.exists(_first_volume(out)):
        return out, ""
    if auto_rename:
        # 改名只针对主文件名，分卷后缀由 7-Zip 拼接。
        renamed = _unique_out_target(out)
        return renamed, "输出文件已存在，本次另存为 %s" % os.path.basename(renamed)
    if overwrite:
        return out, ""
    raise ValueError("输出文件已存在: %s；如需替换请勾选「覆盖已有文件」，"
                     "或勾选「自动重命名」另存一份" % os.path.basename(out))


def archive_format_capabilities(fmt):
    """给前端置灰用的格式能力，与 do_archive 的实际分支保持一致。"""
    base = (fmt or '').strip().lower()
    zip_like = ('zip', 'jar', 'whl', 'apk', 'epub', 'docx', 'xlsx', 'pptx', 'odt', 'ods', 'odp')
    volume_formats = ('7z', 'tar.gz', 'tgz', 'tar.bz2', 'tbz2', 'tar.xz', 'txz',
                      'tar.zst', 'tzst') + zip_like
    # 7-Zip 对 tar/gzip/bzip2/xz 的 -p 会静默忽略（压出来仍是明文），
    # 只有 7z（-mhe=on 连同文件名一起加密）和 ZIP（自研 AES 写入器）真正支持加密。
    return {'volume': base in volume_formats,
            'archiveCodepage': base in zip_like,
            'password': base in ('7z', 'zip'),
            'passwordEncoding': base == 'zip'}


def _output_names(out):
    """输出归档本体与它当前的所有分卷名（同一目录下）。"""
    base = os.path.basename(out)
    directory = os.path.dirname(out) or "."
    names = [base]
    try:
        for name in os.listdir(directory):
            if name.startswith(base + ".") and name[len(base) + 1:].isdigit():
                names.append(name)
    except OSError:
        pass
    return directory, names


def _promote_output(temp, final):
    """把临时名写成的归档及分卷换成正式文件名。

    7-Zip 的 a 命令只会往已有归档里追加/更新条目，旧内容会残留，
    所以覆盖时先写到临时名，成功后再整体替换，中途失败旧包仍完好。
    新包分卷比旧包少时，多出来的旧分卷要一起清掉。
    """
    directory = os.path.dirname(final) or "."
    tbase = os.path.basename(temp)
    fbase = os.path.basename(final)
    _, tnames = _output_names(temp)
    kept = set()
    failed = []
    for name in tnames:
        rest = name[len(tbase):]
        src = os.path.join(directory, name)
        if not os.path.exists(src):
            continue
        try:
            os.replace(src, os.path.join(directory, fbase + rest))
            kept.add(fbase + rest)
        except OSError as e:
            # 替换失败必须记账：只要还有一个分卷没换过去，就绝不能删旧包，
            # 否则会留下半新半旧的包，甚至旧包被删光、数据丢失。
            failed.append("%s: %s" % (name, e))
    if failed:
        raise RuntimeError("归档已生成，但替换正式文件名失败（%s）；旧文件已保留，请检查目录权限后重试" %
                           "；".join(failed[:5]))
    _, old = _output_names(final)
    for name in old:
        if name in kept:
            continue
        try:
            os.unlink(os.path.join(directory, name))
        except OSError:
            pass
    return final


def do_archive(job, params):
    sources = params.get("sources") or []
    if not isinstance(sources, list) or not sources:
        raise ValueError("请至少选择一个文件或目录")
    sources = [safe_path(p, must_exist=True) for p in sources]
    uid = params.get("uid")
    for p in sources:
        if acl_denied(p, uid, "read"):
            raise ValueError("当前用户没有读取源文件的权限: %s" % p)
    out = safe_path(params.get("output"))
    if acl_denied(os.path.dirname(out) or out, uid, "write"):
        raise ValueError("当前用户没有写入输出目录的权限")
    # 输出文件与旧分卷的冲突：先按用户选择改名，再决定是否放行覆盖。
    # 必须在记录 _preexisting 之前处理，否则改名后的新名字会被当成「用户旧文件」保护起来。
    auto_rename = bool(params.get("autoRename"))
    overwrite = bool(params.get("overwrite"))
    out, note = _resolve_out_conflict(out, overwrite, auto_rename)
    # 覆盖时先写到临时名，成功后再整体替换：中途取消或报错都不会毁掉用户原有的压缩包。
    final_out = out
    if overwrite and not auto_rename:
        out = os.path.join(os.path.dirname(out) or ".",
                           ".YuZip-over-%s-%s" % (job["id"], os.path.basename(out)))

    def _finish(result):
        """收尾：覆盖模式把临时归档换成正式名字，并把说明挂上。"""
        if out != final_out:
            _promote_output(out, final_out)
            result["output"] = final_out
        if note:
            result["note"] = note
        return result

    # 记录运行前已存在的输出/分卷，因此失败的压缩任务绝不会删除用户旧文件。
    job["_preexisting"] = set()
    try:
        base0 = os.path.basename(out)
        dir0 = os.path.dirname(out) or "."
        for name in os.listdir(dir0):
            if name == base0 or (name.startswith(base0 + ".") and name[len(base0) + 1:].isdigit()):
                job["_preexisting"].add(name)
    except OSError:
        pass
    out_dir = os.path.dirname(final_out)
    for p in sources:
        if p == final_out:
            raise ValueError("输出文件不能与源文件相同: %s" % p)
        if os.path.isdir(p) and (final_out == p or final_out.startswith(p + os.sep)):
            raise ValueError("输出文件不能放在待压缩目录内部，否则归档会包含自身")
    fmt = params.get("fmt") or params.get("format") or "7z"
    # 非 zip 的自定义密码编码没有实现，提前拦住并说明原因，不要让用户误以为设置已生效。
    pwd_encoding_input = (params.get("passwordEncoding") or "").strip()
    if (pwd_encoding_input and pwd_encoding_input.lower() not in ("utf-8", "utf8", "auto")
            and fmt.strip().lower() != "zip"):
        raise ValueError("密码编码目前仅支持 ZIP 格式，请改用 ZIP 或将密码编码保持为 UTF-8")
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
    # 压缩侧的密码编码：只有自研 AES ZIP 写入器支持；7-Zip 的 -p 固定按 UTF-8 派生。
    pwd_encoding = (params.get("passwordEncoding") or "").strip()
    if pwd_encoding.lower() in ("utf-8", "utf8", "auto"):
        pwd_encoding = ""
    parent = os.path.dirname(out)
    if parent:
        os.makedirs(parent, exist_ok=True)

    common = ["-mx=%d" % level, "-mmt=%d" % threads if threads else "-mmt=on"]
    if password:
        common.append("-p%s" % password)
        if fmt == "7z":
            common.append("-mhe=on")
# Linux CLI 总以 UTF-8 存归档名，且没有 -mcu 开关（25+ 会报 E_INVALIDARG）；界面用 0 表示不分卷。
    vol_args = ["-v%s" % volume] if volume and volume not in ("0", "0b", "0k", "0m", "0g") else []

    # 旧式代码页文件名：7-Zip CLI 无可靠开关，ZIP 改用 Python zipfile 直接写原始字节。
    wanted_cp = (params.get("archiveCodepage") or params.get("codepage") or "").strip().lower()
    if wanted_cp in ("utf-8", "utf8", "auto"):
        wanted_cp = ""
    tar_map = {
        "tar.gz": "gzip", "tgz": "gzip", "tar.bz2": "bzip2", "tbz2": "bzip2",
        "tar.xz": "xz", "txz": "xz",
    }
    # 7-Zip 能解压但无法创建（没有可用的自由编码器）的格式。
    create_only = {
        "rar", "rar5", "lzh", "lha", "arj",
    }
    base_fmt = fmt.lower()
    # 7-Zip 对 tar/tar.gz/bzip2/xz/zstd 等格式的 -p 会静默忽略，压出来仍是明文；
    # 若这些格式指定了密码，宁可明确报错，也不能让用户误以为包已加密。
    if password and base_fmt not in ("7z", "zip"):
        raise ValueError("当前格式（%s）不支持加密：7-Zip 会忽略密码并生成明文归档；"
                         "请改用 7z（连同文件名一起加密）或 zip" % base_fmt)
    if wanted_cp and wanted_cp not in ("auto", "gbk", "gb18030", "big5", "cp936", "cp950", "cp932", "cp949", "cp437", "cp850", "shift-jis", "shift_jis", "euc-kr"):
        raise ValueError("不支持的文件名编码: %s" % wanted_cp)
    zip_like = ("zip", "jar", "whl", "apk", "epub", "docx", "xlsx", "pptx", "odt", "ods", "odp")
    if wanted_cp and base_fmt in zip_like:
        if password:
            raise ValueError("传统编码 ZIP 由内置写入器生成，不支持加密；请改用 UTF-8 编码并设置密码")
        codec = {"cp936": "gbk", "cp950": "big5", "shift-jis": "cp932", "shift_jis": "cp932", "euc-kr": "cp949"}.get(wanted_cp, wanted_cp)
        return _finish(zip_archive_with_codec(job, sources, out, codec, level, volume))
    if wanted_cp and base_fmt != "zip":
        raise ValueError("非 UTF-8 文件名编码目前仅支持 ZIP 格式，请选择 ZIP 或改用 UTF-8")
    # 密码编码：7-Zip 的 -p 一律按 UTF-8 字节派生密钥且没有编码开关，
    # 要压出「GBK 密码」这类与老工具互操作的包，只能走自研 WinZip AES 写入器（仅 ZIP）。
    if password and pwd_encoding and base_fmt != "zip":
        raise ValueError("密码编码目前仅支持 ZIP 格式（7-Zip 的密码固定按 UTF-8 处理）；"
                         "请改用 ZIP，或将「密码编码」保持为 UTF-8")
    if password and base_fmt == "zip":
        # ZIP 加密一律走自研 WinZip AES 写入器（UTF-8 密码也不例外）：
        # 内置 7-Zip 26.06 的 zip+-p 存在 E_INVALIDARG 压不了，25.01 正常；
        # 自研写入器顺带解决编码问题，产出的包 7-Zip 与常见工具都能解。
        if volume and volume not in ("0", "0b", "0k", "0m", "0g"):
            raise ValueError("加密 ZIP 暂不支持分卷；如需分卷请使用 7z 格式")
        return _finish(zip_archive_aes(job, sources, out, password, pwd_encoding or "utf-8", level))
    if base_fmt in create_only:
        raise ValueError("7-Zip 可解压 %s，但没有开源压缩器可创建该格式；请用 7z/zip/tar.* 代替。" % fmt)
    # Zstandard：7-Zip 的 Linux CLI 能读取 .zst，但创建时报告 E_NOTIMPL，
    # 因此改为把 tar 通过系统 zstd 编码器进行流式处理。
    if base_fmt in ("zst", "zstd", "tar.zst", "tzst"):
        zstd_bin = shutil.which("zstd")
        if not zstd_bin:
            raise ValueError("当前系统没有 zstd 编码器，无法创建 %s；请改用 7z/zip/tar.gz" % fmt)
        stream_dir = tempfile.gettempdir()
        dummy = os.path.join(stream_dir, ".YuZip-stream-%s.tar" % job["id"])
        try:
            os.unlink(dummy)
        except OSError:
            pass
        p1 = subprocess.Popen([SEVENZ, "a", "-ttar", "-so", "-y", "-bb0", dummy] + sources,
                              cwd=stream_dir, stdin=subprocess.DEVNULL,
                              stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        zlevel = "-%d" % max(1, min(19, level))
        # 加 -f 允许覆盖已存在的输出文件（其他格式分支都带 -y 可覆盖）。
        p2 = subprocess.Popen([zstd_bin, "-q", "-f", zlevel, "-o", out],
                              stdin=p1.stdout, stdout=subprocess.PIPE,
                              stderr=subprocess.STDOUT, text=True,
                              errors="surrogateescape", bufsize=1)
        p1.stdout.close()
        job["proc"] = p2
        job["procs"] = [p1, p2]
        lines = []
        for line in p2.stdout:
            line = line.rstrip("\r\n")
            if line.strip():
                lines.append(line)
                job["log"].append(line)
        p2.wait()
        p1.wait()
        job["proc"] = None
        job["procs"] = []
        if job.get("cancelled"):
            _drop_partial(out, job.get("_preexisting"))
            raise RuntimeError("任务已取消")
        if p2.returncode != 0 or p1.returncode != 0:
            _drop_partial(out, job.get("_preexisting"))
            raise RuntimeError("压缩失败（tar.zst 管道退出码 %d/%d）" % (p1.returncode, p2.returncode))
        return _finish({"output": out, "format": fmt, "method": "tar-zstd-pipe",
                        "volumes": count_volumes(out), "outputLog": "\n".join(lines[-100:])})
    if base_fmt in tar_map:
# tar 流式送进压缩器：-so 下第一个非开关参数是归档名，因此用永不落盘的占位符。
        stream_dir = tempfile.gettempdir()
        dummy = os.path.join(stream_dir, ".YuZip-stream-%s.tar" % job["id"])
        try:
            os.unlink(dummy)
        except OSError:
            pass
        p1 = subprocess.Popen([SEVENZ, "a", "-ttar", "-so", "-y", "-bb0", dummy] + sources,
                              cwd=stream_dir,
                              stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL)
# 压缩级别属于压缩器阶段，放错位置会让 -mx 对 .tar.gz/.bz2/.xz 被静默忽略。
        cmd2 = ([SEVENZ, "a", "-t%s" % tar_map[base_fmt], "-si", "-y",
                 "-mx=%d" % level] + (["-mmt=%d" % threads] if threads else ["-mmt=on"])
                + vol_args + ["--", out])
        p2 = subprocess.Popen(cmd2, stdin=p1.stdout, stdout=subprocess.PIPE,
                              stderr=subprocess.STDOUT, text=True,
                              errors="surrogateescape", bufsize=1)
        p1.stdout.close()
        job["proc"] = p2
        # 保留两端，这样取消操作也会停止 tar 生产者。
        job["procs"] = [p1, p2]
        lines = []
        for line in p2.stdout:
            line = line.rstrip("\r\n")
            if line.strip():
                lines.append(line)
                job["log"].append(line)
        p2.wait()
        p1.wait()
        job["proc"] = None
        job["procs"] = []
        if job.get("cancelled"):
            _drop_partial(out, job.get("_preexisting"))
            raise RuntimeError("任务已取消")
        if p2.returncode != 0 or p1.returncode != 0:
            _drop_partial(out, job.get("_preexisting"))
            raise RuntimeError("压缩失败（tar 管道退出码 %d/%d）" % (p1.returncode, p2.returncode))
        return _finish({"output": out, "format": fmt, "method": "7zzs-tar-pipe",
                        "volumes": count_volumes(out),
                        "outputLog": "\n".join(lines[-100:])})

    type_map = {"gz": "gzip", "bz2": "bzip2", "xz": "xz", "7z": "7z", "zip": "zip", "tar": "tar"}
    ztype = type_map.get(base_fmt, base_fmt)
    args = ["a", "-t%s" % ztype] + common + vol_args + ["--", out] + sources
    try:
        rc, out_log = run7z(args, job=job)
    except Exception:
        _drop_partial(out, job.get("_preexisting"))
        raise
    if rc != 0:
        _drop_partial(out, job.get("_preexisting"))
        raise RuntimeError("压缩失败（退出码 %d）: %s" % (rc, out_log[-800:]))
    return _finish({"output": out, "format": fmt, "method": "7zzs",
                    "volumes": count_volumes(out), "outputLog": out_log[-4000:]})


# ----------> HTTP 处理器 <---------

class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        # UnixStreamServer 用字符串作为 client_address，而
        # BaseHTTPRequestHandler.address_string() 无法对字符串做索引。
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
        if path == "/api/ping":
# 界面周期性探活用，不启动子进程，可每几秒调用一次。
            json_response(self, 200, {"ok": True, "app": APP_NAME})
            return
        if path == "/api/config":
            ver = engine_version()
            uid = self._uid()
            home = ""
            if str(uid).isdigit():
                for vol in range(1, 10):
                    guess = "/vol%d/%d" % (vol, int(uid))
                    if os.path.isdir(guess):
                        home = guess
                        break
            formats = ["7z", "zip", "tar", "tar.gz", "tar.bz2", "tar.xz", "tar.zst", "gz", "bz2", "xz"]
            json_response(self, 200, {
                "ok": True, "app": APP_NAME, "engine": ver,
                "codepages": codepage_choices(),
                "formats": formats,
                "archiveCapabilities": {f: archive_format_capabilities(f) for f in formats},
                "extractOnly": ["rar", "rar5", "arj", "lzh", "iso", "cab", "wim"],
                "home": home,
                "browseRoots": authorized_roots(uid),
            })
            return
        if path == "/api/jobs":
            r = {"ok": True, "jobs": list_jobs()}
            r.update(job_queue_info())
            json_response(self, 200, r)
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
        if path == "/api/job/log":
# 按需拉取完整日志：轮询只回传末尾 60 行，这里返回全部（最多 300 行）。
            q = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
            jid = q.get("id", [""])[0]
            with JOBS_LOCK:
                job = JOBS.get(jid)
                lines = list(job["log"]) if job else None
            if lines is None:
                error(self, 404, "任务不存在")
            else:
                json_response(self, 200, {"ok": True, "log": lines})
            return
        if path.startswith("/api/"):
            error(self, 404, "未知接口")
            return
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

        if path == "/api/parallel":
            action = data.get("action") or "get"
            if action == "set":
                try:
                    n = set_parallel(data.get("max"))
                except ValueError as exc:
                    # 参数非法时已回 400，必须立刻返回：否则 n 未绑定会抛
                    # UnboundLocalError，并在同一连接上重复写一次响应破坏帧同步。
                    error(self, 400, str(exc))
                    return
                pump_jobs()
                json_response(self, 200, {"ok": True, "max": n, **job_queue_info()})
                return
            json_response(self, 200, {"ok": True, **job_queue_info()})
            return

        if path == "/api/cancel":
            jid = data.get("id", "")
            with JOBS_LOCK:
                job = JOBS.get(jid)
                procs = list(job.get("procs") or []) if job else []
                proc = job.get("proc") if job else None
            if job:
                job["cancelled"] = True
# 任务还在排队就直接从队列摘除，避免一直显示“排队中”。
            with PARALLEL_LOCK:
                for queued in [item for item in _JOB_QUEUE if item[0] == jid]:
                    try:
                        _JOB_QUEUE.remove(queued)
                    except ValueError:
                        pass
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
# 列目录很快且就地渲染，直接返回结果而不是任务 ID。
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
            finally:
# /api/list 不经过 worker()，临时 SFX 切片在这里清理。
                for tmp in job.pop("tempfiles", []):
                    try:
                        os.unlink(tmp)
                    except OSError:
                        pass
            result["ok"] = True
            json_response(self, 200, result)
            return

        if path == "/api/probe":
            try:
                result = probe_archive(data.get("path"))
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

        if path == "/api/stat":
            try:
                items = stat_sources(data.get("paths") or [], uid)
            except Exception as exc:
                error(self, 400, str(exc))
                return
            json_response(self, 200, {"ok": True, "items": items})
            return

        if path == "/api/vault":
            action = data.get("action") or "list"
            # 网关环境下只认注入的 uid，请求体里的 uid 仅本地调试时使用。
            gateway_uid = self._uid()
            uid = gateway_uid if gateway_uid else data.get("uid")
            try:
                if action == "list":
                    items = vault_list(uid)
                elif action == "save":
                    vault_remember(uid, data.get("password"), data.get("label"),
                                   data.get("path"))
                    items = vault_list(uid)
                elif action == "update":
                    if not vault_update(uid, data.get("id"), data.get("password"),
                                        data.get("label")):
                        error(self, 400, "没有找到要修改的密码条目")
                        return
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
            # 密码只会回传给拥有该密码的网关用户。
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
        submit_job(jid, fn, data)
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
