#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""YuZip 后端：fnOS 网关后的 Unix-socket HTTP 服务，仅用标准库。

压缩交给内置 7zzs；旧式编码文件名的 ZIP 走 zipfile，以便按代码页修复乱码。
"""

import collections
import ctypes
import ctypes.util
import queue as _queue
import hashlib
import hmac
import json
import os
import re
import shutil
import signal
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
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler

# 可选依赖，缺失时回退到内置的字节评分逻辑。
try:
    from charset_normalizer import from_bytes as charset_from_bytes
except ImportError:
    charset_from_bytes = None

# AES 后端优先级：pycryptodome → libcrypto EVP → openssl CLI → 纯 Python。
try:
    from Crypto.Cipher import AES as _PyCryptoAES
except ImportError:
    _PyCryptoAES = None
_AES_ECB_CACHE = {}       # key -> 可复用的 ECB cipher（无需每次重新做密钥扩展）
_AES_ECB_CACHE_MAX = 16
_CACHE_LOCK = threading.RLock()  # 保护下列共享缓存的读写与淘汰
_EVP_AES = None           # libcrypto EVP 函数集（首次使用时初始化）
_EVP_AES_FAILED = False   # 初始化失败后不再重试，避免每次解密都去 dlopen

APP_NAME = "com.yu.yuzip"
APPDEST = os.environ.get("TRIM_APPDEST", os.path.dirname(os.path.abspath(__file__)))
WWW_DIR = os.environ.get("YUZIP_WWW", os.path.join(APPDEST, "www"))
SEVENZ = os.environ.get("YUZIP_7Z", os.path.join(APPDEST, "bin", "7zzs"))
GATEWAY_PREFIX = os.environ.get("GATEWAY_PREFIX", "/app/com-yu-yuzip").rstrip("/")
SOCKET_PATH = os.environ.get("SOCKET_PATH", os.path.join(APPDEST, "app.sock"))
# socket 访问模式：默认仅属主可访问，网关以其他用户运行时可用环境变量放宽。
SOCKET_MODE = int(os.environ.get("YUZIP_SOCKET_MODE", "0o600"), 8)
API_SOCKET = "/var/run/trim_open_gateway_apiscope.socket"

VOL_RE = re.compile(r"^/vol\d+(/|$)")
VOL_ROOT_RE = re.compile(r"^/vol\d+$")

def valid_uid(uid):
    """网关 uid 必须是纯数字，避免 isdigit 接受 unicode 数字后 int() 行为不一致。"""
    return bool(re.fullmatch(r"[0-9]+", str(uid or "")))
JOBS = {}
JOBS_LOCK = threading.Lock()
# 输出名分配与临时文件清理需串行，避免并发写入互相覆盖。
OUTPUT_NAME_LOCK = threading.Lock()

MAX_BODY = 2 * 1024 * 1024
JOB_KEEP_SECONDS = 3600
JOB_MAX = 200
# /api/stat 统计上限：限制路径数与单目录递归文件数，防止同步阻塞DoS。
STAT_MAX_PATHS = 200
STAT_MAX_FILES = 100000

# 解压容量上限，防止压缩炸弹写满磁盘（可用环境变量覆盖）。
EXTRACT_MAX_BYTES = int(os.environ.get("YUZIP_EXTRACT_MAX_BYTES", str(64 * 1024 ** 3)))
EXTRACT_MAX_RATIO = int(os.environ.get("YUZIP_EXTRACT_MAX_RATIO", "2000"))
# 解压前预留的磁盘空间：可用空间须大于「解压体积 + 该预留」才放行。
EXTRACT_FREE_MARGIN = int(os.environ.get("YUZIP_EXTRACT_FREE_MARGIN", str(512 * 1024 ** 2)))

# 任务并行
# 最多并行 get_parallel() 个 heavy 任务，其余排队；上限可持久化。
DEFAULT_PARALLEL = 3
PARALLEL_MIN, PARALLEL_MAX = 1, 16
# 持久化在运行数据目录（TRIM_PKGVAR 由 fnOS 注入）。
PARALLEL_FILE = os.environ.get("YUZIP_PARALLEL_FILE", os.path.join(
    os.environ.get("TRIM_PKGVAR") or APPDEST,
    "parallel.json"))
PARALLEL_LOCK = threading.Lock()
# 内存缓存一份，避免 /api/jobs 每秒轮询都读盘。
_PARALLEL_CACHE = None

# 并发槽位
# heavy：7z/xz 自带多线程，多开只增抢核，用界面配置的上限。
# light：zip/tar.gz 与解压是单线程，按核数放宽。
LIGHT_MAX = 16          # light 上限，防止核数很多时一次起太多进程
LIGHT_TASK_MB = 160     # 单个 light 任务的经验内存峰值
HEAVY_FMTS = frozenset((
    "7z", "xz", "txz", "tar.xz", "bz2", "tbz2", "tar.bz2",
    "zst", "zstd", "tzst", "tar.zst",
))

_JOB_QUEUE = collections.deque()   # (任务号, 函数, 参数, 槽位类别)
_RUNNING = 0           # heavy 占用数
_RUNNING_LIGHT = 0     # light 占用数
_MEM_CACHE = None      # (monotonic, 可用内存 MB)，避免轮询反复读 /proc
_FORMAT_CACHE = {}       # 路径 -> (大小, mtime_ns, 格式)：避免列表/解压反复嗅探同一文件
_FORMAT_CACHE_MAX = 256  # 缓存上限，防止长期运行后无限增长
# 前缀探测要读尾部 64 KiB，按 (大小, mtime_ns) 缓存。
_ZIP_PREFIX_CACHE = {}
_ZIP_PREFIX_CACHE_MAX = 256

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
    fd, tmp = tempfile.mkstemp(prefix=".YuZip-parallel-", dir=directory)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump({"max": n}, fh)
    os.replace(tmp, PARALLEL_FILE)
    global _PARALLEL_CACHE
    _PARALLEL_CACHE = n
    return n

def cpu_count():
    """可用 CPU 数：优先按进程亲和性取，容器/cgroup 限制下也能拿到真实核数。"""
    try:
        n = len(os.sched_getaffinity(0))
    except (AttributeError, OSError):
        n = os.cpu_count() or 4
    return max(1, n)

def available_mb():
    """Linux 可用内存 MB，取不到返回 None。缓存 2 秒，避免轮询反复读 /proc。"""
    global _MEM_CACHE
    now = time.monotonic()
    with _CACHE_LOCK:
        if _MEM_CACHE and now - _MEM_CACHE[0] < 2.0:
            return _MEM_CACHE[1]
    value = None
    try:
        with open("/proc/meminfo", "r", encoding="utf-8") as fh:
            for line in fh:
                if line.startswith("MemAvailable:"):
                    value = int(line.split()[1]) // 1024
                    break
    except (OSError, ValueError, IndexError):
        value = None
    with _CACHE_LOCK:
        _MEM_CACHE = (now, value)
    return value

def light_limit(running_heavy=0):
    """light 并发上限：heavy 吃核，按「heavy 数 + 1」平分；内存紧张时收缩防 OOM。"""
    cores = cpu_count()
    limit = min(LIGHT_MAX, cores)
    free = available_mb()
    if free is not None and free > 0:
        limit = min(limit, max(1, free // LIGHT_TASK_MB))
    if running_heavy:
        limit = min(limit, max(1, cores // (running_heavy + 1)))
    return max(1, limit)

def job_slot_kind(fn, params):
    """按格式判断槽位类别：heavy 为自身多线程，light 为单线程。不嗅探文件。"""
    if getattr(fn, "__name__", "") != "do_archive":
        return "light"      # 解压一律单线程
    fmt = (params.get("fmt") or "7z").strip().lower()
    if fmt == "zip":        # 自研 ZIP 写入器是单线程的
        return "light"
    return "heavy" if fmt in HEAVY_FMTS else "light"

# 辅助函数

def log(msg):
    # 命令可能带原始字节，先转成可编码文本再记录。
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
    # 返回解析后的 realpath，让校验与后续读写针对同一个名称。
    return real

def recheck_path(path):
    """写入前复核：校验后父目录若被换成软链指向别处，立即拒绝。

    path 来自 safe_path，已是 realpath；若期间有上级目录被替换成符号链接，
    重新求 realpath 会与传入值不一致，据此拦下 TOCTOU 越界写。
    """
    if os.path.realpath(path) != path:
        raise ValueError("目标路径在校验后发生变化，已取消: %s" % path)

def stat_sources(paths, uid):
    """返回每个源文件的大小/类型信息，以便界面显示文件列表。"""
    if not isinstance(paths, list):
        raise ValueError("paths 必须是数组")
    if len(paths) > STAT_MAX_PATHS:
        raise ValueError("一次最多统计 %d 个路径" % STAT_MAX_PATHS)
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
                        if item["files"] >= STAT_MAX_FILES:
                            item["error"] = "目录文件过多，仅统计前 %d 个" % STAT_MAX_FILES
                            break
                        try:
                            item["size"] += os.path.getsize(os.path.join(root, name))
                            item["files"] += 1
                        except OSError:
                            pass
                    if item["files"] >= STAT_MAX_FILES:
                        break
            else:
                item["size"] = os.path.getsize(p)
                item["files"] = 1
        except Exception as exc:
            item["error"] = str(exc)
        out.append(item)
    return out

def authorized_roots(uid):
    """列出当前用户可访问的存储根，供浏览器快捷跳转。

    只枚举卷根与用户主目录（不扫全盘），逐个按 ACL 与真实访问能力复核。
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
            guess = "/vol%d/%d" % (vol, int(uid)) if valid_uid(uid) else "/vol%d/1000" % vol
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

    def _visible(item):
        name, child, is_dir = item
        if acl_denied(child, uid, "read"):
            return None
        return {"name": name, "path": child, "dir": is_dir}

    # ACL 查询是网络往返，大目录首次浏览串行会拖到数秒；小并发池摊平延迟。
    todo = []
    for name in names:
        if name.startswith("."):
            continue
        child = os.path.join(real, name)
        try:
            is_dir = os.path.isdir(child)
            if not (is_dir or os.path.isfile(child)):
                continue
        except OSError:
            continue
        todo.append((name, child, is_dir))
    if len(todo) > 1:
        with ThreadPoolExecutor(max_workers=min(8, len(todo))) as pool:
            entries = [e for e in pool.map(_visible, todo) if e]
    else:
        entries = [e for e in (_visible(t) for t in todo) if e]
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
    """被占用时按 7-Zip 规则造不冲突的新名字。

    序号插在最后一个扩展名前（a.tar.gz → a.tar_1.gz）；无扩展名或点开头时接末尾。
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

# 7-Zip 无法解码的名字有两种表示：旧版映射到专用区 U+EF00+byte，
# 26.x 透传原始字节（Python 解码成代理转义 U+DC80..U+DCFF）。
PUA_BASE = 0xEF00

def has_raw_bytes(name):
    """当名称携带的是无法解码的文件名字节而非文本时为 True。"""
    return any(0xEF00 <= ord(ch) <= 0xEFFF or 0xDC80 <= ord(ch) <= 0xDCFF
               for ch in name)

def pua_escape(name):
    """把名称中的原始字节暂存为专用区文本（U+EF00+byte），以便编码成 JSON。

    必须整名转换：旧式编码里某些字节序列本身合法 UTF-8，只改代理字符会丢字节。
    """
    if not any(0xDC80 <= ord(ch) <= 0xDCFF for ch in name):
        return name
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
        # 拼接所有名称的原始字节再判定，单个短文件名统计信息不足。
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

# ACL 查询结果短 TTL 缓存：browse 大目录会对每个条目各做一次 unix-socket 往返，
# 串行下千级条目要数秒且阻塞请求线程。只缓存读模式（写/删权限每次实时查询，收紧安全面）。
ACL_CACHE_TTL = float(os.environ.get("YUZIP_ACL_CACHE_TTL", "10"))
_ACL_CACHE = {}
_ACL_CACHE_LOCK = threading.Lock()

def _acl_cached(cache_key):
    if ACL_CACHE_TTL <= 0:
        return None
    with _ACL_CACHE_LOCK:
        hit = _ACL_CACHE.get(cache_key)
        if hit is None:
            return None
        expires, value = hit
        if expires <= time.monotonic():
            _ACL_CACHE.pop(cache_key, None)
            return None
        return value

def _acl_cache_store(cache_key, value):
    if ACL_CACHE_TTL <= 0:
        return
    with _ACL_CACHE_LOCK:
        _ACL_CACHE[cache_key] = (time.monotonic() + ACL_CACHE_TTL, value)

def check_acl(path, uid, mode="read"):
    """为当前网关用户调用 trim.file.checkUserACL：True 允许、False 拒绝。

    默认拒绝失败关闭；只有显式打开开发开关且没有网关 token 时才返回 None。
    """
    token = os.environ.get("TRIM_API_TOKEN", "")
    if not token:
        if os.environ.get("YUZIP_DEV_NO_ACL", "") in ("1", "true", "yes", "on"):
            # 仅本地开发显式放行；生产缺 token 必须拒绝。
            return None
        log("ACL check: missing TRIM_API_TOKEN, denying")
        return False
    if not uid:
        # 缺网关注入的 uid，说明请求并非来自网关，拒绝。
        log("ACL check: missing X-Trim-Userid, denying")
        return False
    # 读模式走缓存；缓存键含路径，每个条目独立。
    cache_key = ("read", path, uid) if mode == "read" else None
    if cache_key is not None:
        cached = _acl_cached(cache_key)
        if cached is not None:
            return cached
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
        result = bool(data.get(key, False))
        if cache_key is not None:
            _acl_cache_store(cache_key, result)
        return result
    except Exception as exc:
        # ACL 不可达必须拒绝，不能退化成所有人可读写。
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

def _check_free_space(dest, need_bytes, job=None):
    """解压前检查目标盘剩余空间，不足则中止并给出明确提示。

    need_bytes 是预估的解压后总体积；再加一层预留空间给文件系统元数据与
    并发写入。取目标目录最近的存在祖先所在分区的 statvfs，兼容 dest 尚不存在
    的情况。statvfs 不可用（Windows 等）时不阻断，交给后续写入报错。
    """
    try:
        st = os.statvfs(nearest_existing(dest))
    except (AttributeError, OSError):
        return
    free = st.f_bavail * st.f_frsize   # 非 root 可用空间才算数
    need = need_bytes + EXTRACT_FREE_MARGIN
    if free >= need:
        return
    def _gib(n):
        return "%.1f GiB" % (n / (1024.0 ** 3))
    msg = ("目标磁盘剩余空间不足：需要约 %s（含 %s 预留），当前仅剩 %s，"
           "已中止解压，请先清理磁盘或更换输出目录"
           % (_gib(need), _gib(EXTRACT_FREE_MARGIN), _gib(free)))
    if job is not None:
        job["log"].append(msg)
    raise ExtractLimitExceeded(msg)

def acl_denied(path, uid, mode="read"):
    """网关 ACL 返回 false 时是否真该拦。

    路径不存在或拿不到属主时网关同样返回 false，故 false 不等于没权限；
    仅自有存储目录可兜底放行（网关对共享根目录 writable 的已知误报），
    必须先做归属校验再做写入探针，禁止被明确拒绝的 uid 借进程权限写别人目录。
    开发开关下 check_acl 返回 None，视为放行。
    """
    if check_acl(path, uid, mode) is not False:
        return False
    if mode == "write":
        target = nearest_existing(path)
        if target != path and check_acl(target, uid, mode) is not False:
            return False
    else:
        target = path
    # 归属校验必须早于任何兜底探针：不能让被网关拒绝的 uid 靠进程权限写他人目录。
    if not _own_storage(target, uid):
        log("ACL denied: %s uid=%s mode=%s (not own storage)" % (path, uid, mode))
        return True
    # 网关对授权目录根本身可能误报 writable=false（其子目录却正常）：
    # 仅在自有目录内用真实写入探针兜底，避免误拦。
    if mode == "write" and os.path.isdir(target) and _probe_dir_writable(target):
        log("ACL said denied but write probe succeeded on own storage, allowing: %s uid=%s" % (path, uid))
        return False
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
    # 网关说不一致但实际可访问：记一笔便于排查，不阻断用户。
    log("ACL said denied, allowing own storage path: %s (%s)" % (path, mode))
    return False

def _probe_dir_writable(directory):
    """真实写入探针：能否在目录里创建并删除一个临时文件。"""
    fd = tmp = None
    try:
        fd, tmp = tempfile.mkstemp(prefix=".yuzip-acl-", dir=directory)
        os.close(fd)
        fd = None
        os.unlink(tmp)
        tmp = None
        return True
    except OSError:
        return False
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
        if tmp is not None:
            _unlink_quiet(tmp)

def _own_storage(path, uid):
    """路径是否位于该网关用户自己的存储目录 /volN/<uid> 之内。

    用 realpath 解析符号链接，避免 /vol1/1000/../其他uid 或软链伪造归属。
    """
    if not valid_uid(uid):
        return False
    parts = os.path.realpath(path).split(os.sep)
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

# 密码库
# 按网关用户分别存储，权限 0600，绝不以明文回传浏览器。

VAULT_FILE = os.environ.get("YUZIP_VAULT", os.path.join(
    os.environ.get("TRIM_PKGVAR") or APPDEST,
    "passwords.json"))
VAULT_KEY_FILE = VAULT_FILE + ".key"
VAULT_LOCK = threading.Lock()
VAULT_MAX = 200
_VAULT_KEY = None

def _vault_key_bytes():
    """0600 的随机密钥文件；兼容首次启动时旧的明文库。"""
    global _VAULT_KEY
    if _VAULT_KEY is not None:
        return _VAULT_KEY
    try:
        with open(VAULT_KEY_FILE, "rb") as fh:
            key = fh.read(32)
        if len(key) < 32:
            raise ValueError("短密钥")
    except (OSError, ValueError):
        key = os.urandom(32)
        directory = os.path.dirname(VAULT_KEY_FILE)
        if directory:
            os.makedirs(directory, exist_ok=True)
        fd = os.open(VAULT_KEY_FILE, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            os.write(fd, key)
        finally:
            os.close(fd)
    _VAULT_KEY = key
    return key

# 用户目录临时产物日志：.YuZip-over-/.YuZip-aes- 等建在输出/解压目录里，
# /tmp 扫清扫不到；进程崩溃时 job["tempfiles"] 随进程消失，落一条日志到运行数据目录，
# 启动清扫时按文件 mtime 兜底删除。每行一个路径（不含换行的常规路径）。
TEMP_JOURNAL = os.environ.get("YUZIP_TEMP_JOURNAL", os.path.join(
    os.environ.get("TRIM_PKGVAR") or tempfile.gettempdir(),
    "tempfiles.journal"))
_TEMP_JOURNAL_LOCK = threading.Lock()

def _temp_journal_add(path):
    try:
        with _TEMP_JOURNAL_LOCK, open(TEMP_JOURNAL, "a", encoding="utf-8") as fh:
            fh.write(path + "\n")
    except OSError:
        pass

def _temp_journal_remove(path):
    """成功清理后从日志去掉对应行；路径不在日志里时不动文件。"""
    try:
        with _TEMP_JOURNAL_LOCK:
            try:
                with open(TEMP_JOURNAL, "r", encoding="utf-8") as fh:
                    lines = fh.readlines()
            except OSError:
                return
            rest = [ln for ln in lines if ln.rstrip("\n") != path]
            if len(rest) == len(lines):
                return
            with open(TEMP_JOURNAL, "w", encoding="utf-8") as fh:
                fh.writelines(rest)
    except OSError:
        pass

def _unlink_quiet(path):
    """尽力删除；不存在或无权删除时静默忽略（清理路径不应盖过原始错误）。"""
    try:
        os.unlink(path)
        _temp_journal_remove(path)
    except OSError:
        pass

def _vault_ctr_xor(key, iv, data):
    """密码库用的 AES-ECB 计数器流异或：iv 按大端整数从 1 递增（与老版本密码库格式兼容）。"""
    stream = b"".join(_aes_ecb_encrypt(key, (int.from_bytes(iv, "big") + i).to_bytes(16, "big"))
                      for i in range(1, len(data) // 16 + 2))
    return (int.from_bytes(data, "big") ^ int.from_bytes(stream[:len(data)], "big")).to_bytes(len(data), "big")

def _cleanup_truncated_zip(out, job):
    """写 ZIP 失败时删掉截断包，但绝不删运行前就存在的用户文件。"""
    preexisting = job.get("_preexisting") or set()
    if os.path.basename(out) not in preexisting:
        _unlink_quiet(out)

def _vault_dec(value):
    """密文为 base64(iv+密文)，明文兼容旧库。"""
    if not isinstance(value, str):
        return value
    if not value.startswith("enc:"):
        return value
    try:
        import base64
        raw = base64.b64decode(value[4:])
        if len(raw) <= 16:
            return ""
        key = _vault_key_bytes()
        iv, body = raw[:16], raw[16:]
        return _vault_ctr_xor(key, iv, body).decode("utf-8")
    except Exception:
        return ""

def _vault_enc(text):
    import base64
    if not isinstance(text, str) or not text:
        return text
    key = _vault_key_bytes()
    iv = os.urandom(16)
    data = text.encode("utf-8")
    cipher = _vault_ctr_xor(key, iv, data)
    return "enc:" + base64.b64encode(iv + cipher).decode("ascii")

def _vault_load():
    """读库并把密码解成明文，兼容旧版未加密的条目。"""
    try:
        with open(VAULT_FILE, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    for items in data.values():
        if not isinstance(items, list):
            continue
        for it in items:
            if isinstance(it, dict) and "password" in it:
                it["password"] = _vault_dec(it["password"])
    return data

def _vault_save(data):
    """落盘前把密码加密，磁盘上不保留明文。"""
    directory = os.path.dirname(VAULT_FILE)
    if directory:
        os.makedirs(directory, exist_ok=True)
    stored = {}
    for key, items in data.items():
        if not isinstance(items, list):
            stored[key] = items
            continue
        entry_list = []
        for it in items:
            if isinstance(it, dict) and "password" in it:
                clone = dict(it)
                clone["password"] = _vault_enc(it["password"])
                entry_list.append(clone)
            else:
                entry_list.append(it)
        stored[key] = entry_list
    fd, tmp = tempfile.mkstemp(prefix=".YuZip-vault-", dir=directory)
    os.fchmod(fd, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(stored, fh, ensure_ascii=False, indent=2)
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

def vault_remember(uid, password, label=""):
    """保存一次密码；已存在则原样保留该条目，不覆盖用户自定义的备注。"""
    # 密码原样保存，首尾空格可能是密码的一部分。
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
        is_new = entry is None
        if is_new:
            entry = {"id": uuid.uuid4().hex[:10], "password": password,
                     "label": (label or "未命名").strip()}
            items.append(entry)
        data[key] = items[-VAULT_MAX:]
        _vault_save(data)
    # 返回是否新建，界面据此区分「已存入」与「已存在」。
    return is_new

def vault_update(uid, entry_id, password, label):
    """按条目 id 修改密码或备注；密码不能为空，且改后不能与别的条目重复。"""
    # 同 vault_remember：密码不裁剪。
    password = password if password is not None else ""
    if not password:
        return False
    with VAULT_LOCK:
        data = _vault_load()
        key = _vault_key(uid)
        items = data.get(key) or []
        target = None
        for it in items:
            if isinstance(it, dict) and it.get("id") == entry_id:
                target = it
                break
        if target is None:
            return False
        # 与别的条目重复时删掉那条，避免重复密码。
        items = [it for it in items
                 if it is target or not (isinstance(it, dict) and it.get("password") == password)]
        target["password"] = password
        if label is not None:
            target["label"] = (label or "未命名").strip()
        data[key] = items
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

# 7z 单次调用默认最长运行时间（秒），防止损坏归档/无响应挂载导致线程永久占槽。
RUN7Z_TIMEOUT = int(os.environ.get("YUZIP_RUN_TIMEOUT", "3600"))

def run7z(args, job=None, timeout=None, capture_log=True):
    # -y 必须紧跟命令，否则 -- 之后会被当成文件名。
    cmd = [SEVENZ, args[0], "-y"] + args[1:]
    log("run: %s" % mask_secrets(cmd))
    timeout = timeout if timeout is not None else RUN7Z_TIMEOUT
    # capture_log=False 时整块读取：逐行解析在 2 万条目时占 57% 耗时。
    # 仍用 Popen 而非 subprocess.run：要注册 job["proc"] 供 /api/cancel 终止，
    # 并在等待期间轮询 cancelled，避免解压预扫（l -slt）阶段点停止无响应。
    if job is None or not capture_log:
        proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, text=True,
                                errors="surrogateescape")
        if job is not None:
            job["proc"] = proc
        chunks = []
        deadline = time.monotonic() + timeout

        def _reader():
            try:
                while True:
                    chunk = proc.stdout.read(1 << 16)
                    if not chunk:
                        break
                    chunks.append(chunk)
            except Exception:
                pass

        reader = threading.Thread(target=_reader, daemon=True)
        reader.start()
        try:
            while reader.is_alive():
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise subprocess.TimeoutExpired(cmd, timeout)
                if job is not None and job.get("cancelled"):
                    proc.kill()
                    proc.wait()
                    raise RuntimeError("任务已取消")
                reader.join(timeout=min(0.5, remaining))
            proc.wait(timeout=max(0.001, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
            # 异常字符串带完整 argv（含 -p明文密码），不能冒泡到 job["error"]。
            raise RuntimeError("7-Zip 处理超时（超过 %d 秒）" % timeout) from None
        finally:
            if job is not None:
                job["proc"] = None
        if job is not None and job.get("cancelled"):
            raise RuntimeError("任务已取消")
        return proc.returncode, "".join(chunks)
    proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, text=True,
                            errors="surrogateescape", bufsize=1)
    job["proc"] = proc
    queue = _queue.Queue()

    def _reader():
        try:
            for line in proc.stdout:
                queue.put(line)
        finally:
            queue.put(None)

    threading.Thread(target=_reader, daemon=True).start()
    lines = []
    deadline = time.monotonic() + timeout
    try:
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise subprocess.TimeoutExpired(cmd, timeout)
            # 取消自检：/api/cancel 读进程表与这里写 job["proc"] 之间有窄竞态，
            # 轮询兜底保证 cancelled 置位后至多 0.5 秒内杀掉子进程。
            if job.get("cancelled"):
                proc.kill()
                proc.wait()
                raise RuntimeError("任务已取消")
            try:
                line = queue.get(timeout=min(0.5, remaining))
            except _queue.Empty:
                continue
            if line is None:
                break
            line = line.rstrip("\r\n")
            # 保留空行：l -slt 用空行分隔成员块。
            lines.append(line)
            if line.strip():
                job["log"].append(line)
            m = re.search(r"(\d{1,3})%", line)
            if m:
                job["progress"] = int(m.group(1))
        proc.wait(timeout=max(0, deadline - time.monotonic()))
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()
        raise RuntimeError("7-Zip 处理超时（超过 %d 秒）" % timeout)
    finally:
        job["proc"] = None
        job["procs"] = []
    if job.get("cancelled"):
        raise RuntimeError("任务已取消")
    return proc.returncode, "\n".join(lines)

def _pump_pipeline(job, procs, timeout=None, stream=None, log=None,
                   collect=False, deadline=None):
    """多进程管道的带 deadline 等待（与 run7z 同款超时防护）。

    - stream: 要逐行读取的 stdout（通常是管道最后一个进程的 stdout）；None 表示仅等待进程。
    - log: 可选列表（一般为 job["log"]），仅非空行追加进去。
    - collect: 是否收集全部行并以 "\\n" 拼接返回。
    - 任一环节超时都 kill 全部 procs 并回收，清理 job 的 proc/procs 状态，
      抛不带 argv（明文密码）的 RuntimeError。
    """
    timeout = timeout if timeout is not None else RUN7Z_TIMEOUT
    deadline = deadline if deadline is not None else time.monotonic() + timeout
    lines = []

    def _expired():
        # 异常命令串只用作内部信号，外层统一转成不含 argv 的 RuntimeError。
        raise subprocess.TimeoutExpired("pipeline", timeout)

    def _kill_all():
        for p in procs:
            if p is None:
                continue
            try:
                if p.poll() is None:
                    p.kill()
            except Exception:
                pass
        for p in procs:
            if p is None:
                continue
            try:
                p.wait()
            except Exception:
                pass

    try:
        if stream is not None:
            q = _queue.Queue()

            def _reader():
                try:
                    for line in stream:
                        q.put(line)
                finally:
                    q.put(None)

            threading.Thread(target=_reader, daemon=True).start()
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    _expired()
                if job is not None and job.get("cancelled"):
                    _kill_all()
                    raise RuntimeError("任务已取消")
                try:
                    line = q.get(timeout=min(0.5, remaining))
                except _queue.Empty:
                    continue
                if line is None:
                    break
                line = line.rstrip("\r\n")
                if collect:
                    lines.append(line)
                if log is not None and line.strip():
                    log.append(line)
        # 所有进程都必须在同一 deadline 内结束；逐行读取提前结束时也要等生产者。
        for p in procs:
            if p is None:
                continue
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                _expired()
            p.wait(timeout=remaining)
    except subprocess.TimeoutExpired:
        _kill_all()
        raise RuntimeError("管道处理超时（超过 %d 秒）" % timeout) from None
    finally:
        if job is not None:
            job["proc"] = None
            job["procs"] = []
    return "\n".join(lines)

def _dos_datetime(ts):
    t = time.localtime(ts)
    if t.tm_year < 1980:
        return 0, 0x21  # 1980-01-01 00:00:00
    # DOS 日期年份上限 2107（7 位），超出会溢出到非法日期。
    year = min(t.tm_year, 2107)
    ddate = ((year - 1980) << 9) | (t.tm_mon << 5) | t.tm_mday
    dtime = (t.tm_hour << 11) | (t.tm_min << 5) | (t.tm_sec // 2)
    return dtime, ddate

def _zip_entries_from_sources(sources):
    """把待压缩路径展开为 (源路径, 归档成员名, 是否目录) 列表；目录按稳定顺序遍历。"""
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
    return entries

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

    entries = _zip_entries_from_sources(sources)
    if not entries:
        raise ValueError("没有可压缩的文件")
    # 传统 ZIP 尾部 32 位大小/偏移，越界直接拒绝，不写 ZIP64。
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
        _cleanup_truncated_zip(out, job)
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
    """用 WinZip AES-256 写加密 ZIP，密码按指定编码派生密钥。

    7-Zip 的 -p 只按 UTF-8 派生，与老工具互操作只能自写：
    method=99 + 0x9901(strength=3)，每成员 salt16+verifier2+AES-CTR+HMAC-SHA1(10)。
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
    # WinZip AES-256：salt 16 字节，派生 66 字节 = key32 + mac32 + verifier2。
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
                # 成员名按 UTF-8 存并置 0x800：加密包不需要乱码修复。
                name = arc.encode("utf-8")
                st = os.stat(full)
                dtime, ddate = _dos_datetime(st.st_mtime)
                if is_dir:
                    offset = fh.tell()
                    fh.write(struct.pack("<4s5H3L2H", b"PK\x03\x04", 20, 0x800, 0, dtime, ddate,
                                         0, 0, 0, len(name), 0) + name)
                    central.append((name, 0, 0, 0, offset, dtime, ddate, True, 0))
                    job["progress"] = int((i + 1) * 100 / total)
                    continue
                offset = fh.tell()
                salt = os.urandom(16)
                derived = hashlib.pbkdf2_hmac("sha1", pwbytes, salt, 1000, 66)
                key, mac, verifier = derived[:32], derived[32:64], derived[64:66]
                # 本地头 method=99；compress_size 先占位，写完回填。
                # uncompressed_size 是真实大小。
                fh.write(struct.pack("<4s5H3L2H", b"PK\x03\x04", 20, 0x801, 99, dtime, ddate,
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
                            # HMAC 覆盖密文，与解压端一致。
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
                flag = 0x801 if not is_dir else 0x800   # bit0 加密，bit11 标记名称为 UTF-8
                made_by = (3 << 8) | 20
                ext_attr = ((0o40755 if is_dir else 0o100644) & 0xFFFF) << 16
                fh.write(struct.pack("<4s6H3L5H2L", b"PK\x01\x02", made_by, 20, flag, method,
                                     dtime, ddate, crc, csize, usize, len(name), extra_len, 0, 0, 0,
                                     ext_attr, offset) + name + (aes_extra if extra_len else b""))
            cd_size = fh.tell() - cd_start
            fh.write(struct.pack("<4s4H2LH", b"PK\x05\x06", 0, 0, len(central), len(central),
                                 cd_size, cd_start, 0))
    except Exception:
        _cleanup_truncated_zip(out, job)
        raise
    return {"output": out, "format": "zip", "method": "raw-zip-aes(deflate)",
            "passwordEncoding": encoding, "count": len(entries)}

def _head_bytes(path, n=512):
    try:
        with open(path, "rb") as f:
            return f.read(n)
    except Exception:
        return b""

def _tar_octal(raw):
    """解析 tar 头里的八进制字段（NUL/空格结尾），无效返回 None。"""
    raw = raw.split(b"\0", 1)[0].strip()
    if not raw:
        return 0
    try:
        return int(raw, 8)
    except ValueError:
        return None

def is_tar_header(header):
    """判断 512 字节是否为有效 tar 头（v7 无魔数，靠校验和与字段格式确认）。"""
    if len(header) < 512:
        return False
    if header[257:262] == b"ustar":
        return True
    stored = _tar_octal(header[148:156])
    size = _tar_octal(header[124:136])
    if stored is None or size is None or size < 0:
        return False
    name = header[0:100].split(b"\0", 1)[0]
    if not name or any(b < 0x20 for b in name):
        return False
    # typeflag：'\0' 与 '0'~'7' 为普通项，GNU/PAX 扩展头也合法。
    if header[156] not in (0, 48, 49, 50, 51, 52, 53, 54, 55, 76, 75, 120, 103):
        return False
    # tar 校验和：校验和字段按空格算，无符号/带符号求和都要比。
    with_space = header[:148] + b" " * 8 + header[156:]
    unsigned = sum(with_space)
    signed = sum(b - 256 if b >= 128 else b for b in with_space)
    return stored == unsigned or stored == signed

def is_gzip_tar(path):
    """gzip/bzip2/xz 流解压后是 tar 时为 True；只解前 512 字节。"""
    # 必须读满 6 字节，xz 魔数就是 6 字节。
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
    return "tar" if is_tar_header(inner) else ""

def detect_format(path):
    """按魔数（不看扩展名）返回规范化格式标签，未知返回空串；结果按 (大小, mtime) 缓存。"""
    try:
        st = os.stat(path)
        key = (st.st_size, st.st_mtime_ns)
        with _CACHE_LOCK:
            hit = _FORMAT_CACHE.get(path)
            if hit and hit[0] == key:
                return hit[1]
    except OSError:
        key = None
    fmt = _detect_format_uncached(path)
    if key is not None:
        with _CACHE_LOCK:
            # 双重检查：并发探测同一路径时只写一次，避免淘汰互相覆盖。
            hit = _FORMAT_CACHE.get(path)
            if hit and hit[0] == key:
                return hit[1]
            if len(_FORMAT_CACHE) >= _FORMAT_CACHE_MAX:
                for old in list(_FORMAT_CACHE)[:_FORMAT_CACHE_MAX // 2]:
                    _FORMAT_CACHE.pop(old, None)
            _FORMAT_CACHE[path] = (key, fmt)
    return fmt

# 魔数认不出时的后缀兜底；复合后缀在前（.tar.gz 先于 .gz）。
SUFFIX_FORMATS = (
    (".tar.gz", "tar.gz"), (".tar.bz2", "tar.bz2"), (".tar.xz", "tar.xz"),
    (".tar.zst", "tar.zst"), (".tgz", "tar.gz"), (".tbz2", "tar.bz2"),
    (".txz", "tar.xz"), (".tzst", "tar.zst"),
    (".zip", "zip"), (".jar", "zip"), (".apk", "zip"), (".docx", "zip"),
    (".xlsx", "zip"), (".pptx", "zip"), (".odt", "zip"), (".ods", "zip"),
    (".odp", "zip"), (".epub", "zip"), (".whl", "zip"),
    (".7z", "7z"), (".rar", "rar"), (".tar", "tar"),
    (".gz", "gzip"), (".bz2", "bzip2"), (".xz", "xz"),
    (".zst", "zstd"), (".zstd", "zstd"), (".cab", "cab"), (".iso", "iso"),
    (".arj", "arj"), (".lzh", "lzh"), (".lha", "lzh"), (".lzma", "lzma"),
    (".wim", "wim"), (".deb", "deb"), (".rpm", "rpm"), (".cpio", "cpio"),
    (".xar", "xar"), (".chm", "chm"), (".hfs", "hfs"), (".dmg", "dmg"),
)

def format_from_suffix(path):
    """魔数识别失败时按扩展名推断压缩包类型；认不出返回空串。"""
    lower = path.lower()
    for suffix, fmt in SUFFIX_FORMATS:
        if lower.endswith(suffix):
            return fmt
    return ""

def detect_with_fallback(path):
    """返回 (格式, 是否由后缀推断)：魔数优先，失败时按后缀兜底，都没有则格式为空。"""
    fmt = detect_format(path)
    if fmt:
        return fmt, False
    suffix_fmt = format_from_suffix(path)
    if suffix_fmt:
        return suffix_fmt, True
    return "", False

def sevenz_type_for(fmt):
    """把内部格式标签换成 7-Zip 的 -t 参数值；复合 tar 流取其外层压缩器。"""
    return {
        "tar.gz": "gzip", "tar.bz2": "bzip2", "tar.xz": "xz", "tar.zst": "zstd",
        "gzip": "gzip", "bzip2": "bzip2", "xz": "xz", "zstd": "zstd",
        "zip": "zip", "7z": "7z", "rar": "rar", "rar5": "rar",
        "tar": "tar", "cab": "cab", "iso": "iso",
        "arj": "arj", "lzh": "lzh", "lzma": "lzma", "wim": "wim",
        "deb": "deb", "rpm": "rpm", "cpio": "cpio", "xar": "xar",
        "chm": "chm", "hfs": "hfs", "dmg": "dmg",
    }.get(fmt, "")

def _detect_format_uncached(path):
    """真正执行魔数嗅探（无缓存版本）。"""
    head = _head_bytes(path, 512)
    if not head:
        return ""
    # ZIP 即使前面拼了很长的前缀仍是 ZIP（见 zip_prefix_offset）。
    if zip_prefix_offset(path) >= 0:
        return "zip"
    if head.startswith(b"7z\xbc\xaf\x27\x1c"):
        return "7z"
    # RAR 自解压包前面带 EXE 启动段，标志不在文件头，需扫一段。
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
    if is_tar_header(head):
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
    # 魔数优先：无后缀或后缀误导的文件仍可能是 tar.gz。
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
    # 识别目录：-slt 的 Folder 字段在 7-Zip 24.x 输出 +（目录）/-（文件），
    # 旧版本输出 True/False。直接 bool("−") 会把所有文件误判为目录，
    # 导致体积守卫漏算文件大小、冲突统计算成 0。故显式解析。
    for e in entries:
        attrs = e.get("Attributes", "") or ""
        folder = e.get("Folder")
        if isinstance(folder, str):
            folder = folder.strip().lower() in ("+", "true", "yes", "1")
        e["Folder"] = bool(folder or attrs.lstrip().startswith("D") or
                           " D " in (" " + attrs + " "))
    folders = [e for e in entries if e["Folder"]]
    if folders:
        # 索引路径后二分求前缀总和，避免 O(n²)。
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

def _tar_list_pipeline(job, path):
    """把外层流展开成 tar 后交给 7z 列目录；返回 -slt 原始输出。"""
    p1 = subprocess.Popen([SEVENZ, "x", "-y", "-so", path], stdin=subprocess.DEVNULL,
                          stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    p2 = subprocess.Popen([SEVENZ, "l", "-slt", "-ttar", "-si"], stdin=p1.stdout,
                          stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                          text=True, errors="surrogateescape")
    p1.stdout.close()
    job["procs"] = [p1, p2]
    job["proc"] = p2
    out = _pump_pipeline(job, [p1, p2], stream=p2.stdout, collect=True)
    if job.get("cancelled"):
        raise RuntimeError("任务已取消")
    return out

def _check_archive_members(entries, total, link_getter, size_confirmed=False,
                           unsafe_message="归档包含不安全的成员路径或链接，已拒绝解压"):
    """体积守卫共用的成员判定：拒绝绝对路径/.. /链接成员，累加非目录成员的 Size。

    link_getter(entry) 返回成员是否为链接；不同 listing 的链接字段不同。
    体积超限时：未确认则抛 SizeConfirmRequired 等用户拍板；已确认则放行（压缩比、路径守卫不受影响）。
    """
    for e in entries:
        raw = e.get("Path") or ""
        name = raw.replace("\\", "/")
        parts = [p for p in name.split("/") if p]
        if name.startswith("/") or ".." in parts or link_getter(e):
            raise ExtractLimitExceeded(unsafe_message)
        if e.get("Folder"):
            continue
        try:
            total += int(float(e.get("Size", 0) or 0))
        except (TypeError, ValueError):
            pass
    if not size_confirmed and total > EXTRACT_MAX_BYTES:
        raise SizeConfirmRequired(total)
    return total

def _archive_size_guard(zpath, job=None, password=None, forced_type=None, size_confirmed=False):
    """7z 主路径解压前用 l -slt 预估总解压体积，超过上限时按确认状态拒绝或放行。

    同时扫描成员路径：拒绝 ..、绝对路径与链接成员，防止路径穿越和链接逃逸。
    返回 (总体积, 成员条目列表)，供上层统计归档内文件总数以识别同名冲突。
    """
    args = ["l", "-slt"]
    if forced_type:
        args.insert(1, "-t%s" % forced_type)
    if password:
        args.append("-p%s" % password)
    args += ["--", zpath]
    _rc, out = run7z(args, job=job, capture_log=False)
    entries = parse_7z_listing(out)
    # 列不出成员时不阻断，交给后续解压命令报错。
    total = _check_archive_members(
        entries, 0, lambda e: bool(e.get("LinkTarget")) or "L" in (e.get("Attributes", "") or "").split(),
        size_confirmed=size_confirmed)
    return total, entries

def _tar_stream_size_guard(path, job=None, size_confirmed=False):
    """tar.gz/tar.bz2/tar.xz 等单流归档解压前的体积与链接防护。

    gzip 头部的 ISIZE 只有低 32 位可靠（mod 2^32），仅作为快速否决；
    准确估值走「外层解压 -> 7z l -ttar -si」拿 tar 内成员 Size 之和，
    同时扫描绝对路径、.. 与符号/硬链接成员，防止路径穿越与链接逃逸。
    估值失败时不阻断，交给后续解压命令报错；真正的链接防护还由 -snl -snh 兜底。
    """
    total = 0
    # gzip 流可直接读尾部 ISIZE 做一次快速否决（膨胀超过 4 GiB 时必然触发）。
    try:
        import struct
        with open(path, "rb") as fh:
            head = fh.read(2)
            if head == b"\x1f\x8b":
                fh.seek(-4, os.SEEK_END)
                isize = struct.unpack("<I", fh.read(4))[0]
                if not size_confirmed and isize > EXTRACT_MAX_BYTES:
                    raise SizeConfirmRequired(isize)
    except SizeConfirmRequired:
        raise
    except OSError:
        pass

    out = _tar_list_pipeline(job, path)
    entries = parse_7z_listing(out)
    # tar 的链接以 Symbolic Link/Hard Link 字段标记，故沿用各自的链接判定。
    # 返回条目数供上层统计归档文件数、识别被跳过的同名冲突。
    total = _check_archive_members(entries, 0, lambda e: bool(
        e.get("Symbolic Link") or e.get("Hard Link")
        or "L" in (e.get("Attributes", "") or "").split()),
        size_confirmed=size_confirmed)
    return total, entries

# 任务管理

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

def new_job(kind, title="", uid=None):
    jid = uuid.uuid4().hex[:12]
    with JOBS_LOCK:
        JOBS[jid] = {
            "id": jid, "kind": kind, "title": title or kind, "done": False, "ok": False,
            "progress": 0, "log": collections.deque(maxlen=300), "error": None, "result": None,
            "proc": None, "procs": [], "cancelled": False,
            "queued": True, "started": time.time(), "finished": None,  # queued→False，worker 启动时改为 False
            "uid": str(uid) if uid is not None else None,
        }
    sweep_jobs()
    return jid

def job_view(jid, uid=None):
    with JOBS_LOCK:
        job = JOBS.get(jid)
        if not job:
            return None
        owner = job.get("uid")
        if owner is not None and str(uid) != owner:
            return None
        return {
            "id": job["id"], "kind": job["kind"], "title": job.get("title", job["kind"]),
            "done": job["done"], "ok": job["ok"], "progress": job["progress"],
            "log": list(job["log"])[-60:], "error": job["error"], "result": job["result"],
            "cancelled": job.get("cancelled", False),
            "queued": job.get("queued", False),
            "started": job.get("started", 0),
            "elapsed": round((job.get("finished") or time.time()) - job.get("started", 0), 1),
            # 需要密码时置位，界面据此弹输入框而非报错。
            "needPassword": job.get("needPassword", False),
            # 体积超限时置位，界面据此弹确认框让用户决定是否继续解压。
            "needConfirm": job.get("needConfirm", False),
        }

def list_jobs(uid=None):
    """当前用户保留任务的快照，最新的在前，供监控面板使用。"""
    with JOBS_LOCK:
        ids = list(JOBS)
    views = [job_view(jid, uid) for jid in ids]
    views = [v for v in views if v]
    views.sort(key=lambda v: v.get("started", 0), reverse=True)
    return views

def worker(jid, fn, params):
    with JOBS_LOCK:
        job = JOBS.get(jid)
    if job is None:
        return
    job["queued"] = False   # 已占用槽位，真正开始运行
    # 排队中被取消则不起子进程，覆盖「已出队未开始」竞态。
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
    except SizeConfirmRequired as exc:
        job["error"] = str(exc)
        job["needConfirm"] = True
        job["result"] = {"sizeBytes": exc.size_bytes}
        log("job %s needs size confirm" % jid)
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
        _release_claim(job.pop("_claim", None))
        for tmp in job.pop("tempfiles", []):
            _unlink_quiet(tmp)

def submit_job(jid, fn, params):
    """将任务排队，并在对应类别的槽位空闲时启动它。"""
    kind = job_slot_kind(fn, params)
    with PARALLEL_LOCK:
        _JOB_QUEUE.append((jid, fn, params, kind))
        pump_jobs_locked()

def pump_jobs():
    with PARALLEL_LOCK:
        pump_jobs_locked()

def pump_jobs_locked():
    """按类别启动任务，调用方须持有 PARALLEL_LOCK。

    扫整队挑第一个能进槽的任务而非 popleft，heavy 占满时后面的 light 仍能启动。
    """
    global _RUNNING, _RUNNING_LIGHT
    heavy_limit = get_parallel()
    started = True
    while started and _JOB_QUEUE:
        started = False
        # 每轮按 heavy 占用重算 light 配额，启动后 break 重来。
        light_lim = light_limit(_RUNNING)
        for item in list(_JOB_QUEUE):
            jid, fn, params, kind = item
            if kind == "heavy":
                if _RUNNING >= heavy_limit:
                    continue
                _RUNNING += 1
            else:
                if _RUNNING_LIGHT >= light_lim:
                    continue
                _RUNNING_LIGHT += 1
            _JOB_QUEUE.remove(item)
            started = True
            _spawn_worker(jid, fn, params, kind)
            break   # 计数已变，重新扫描

def _spawn_worker(jid, fn, params, kind):
    def run():
        try:
            worker(jid, fn, params)
        finally:
            global _RUNNING, _RUNNING_LIGHT
            with PARALLEL_LOCK:
                if kind == "heavy":
                    _RUNNING -= 1
                else:
                    _RUNNING_LIGHT -= 1
                pump_jobs_locked()   # 释放槽位后拉起下一个
    threading.Thread(target=run, daemon=True).start()

def job_queue_info():
    with PARALLEL_LOCK:
        return {"max": get_parallel(), "running": _RUNNING,
                "queued": len(_JOB_QUEUE),
                "lightMax": light_limit(_RUNNING), "lightRunning": _RUNNING_LIGHT}

# 操作

# MP4 头伪装 ZIP 时，从文件头往后有界扫描 PK 魔数的上限（16 MiB）。
MP4_ZIP_SCAN_LIMIT = 16 * 1024 * 1024


def zip_prefix_offset(path):
    """返回 ZIP 在文件中的起始偏移；按 (大小, mtime) 缓存，避免同一文件反复读尾部。"""
    try:
        st = os.stat(path)
        key = (st.st_size, st.st_mtime_ns)
        with _CACHE_LOCK:
            hit = _ZIP_PREFIX_CACHE.get(path)
            if hit and hit[0] == key:
                return hit[1]
    except OSError:
        key = None
    offset = _zip_prefix_offset_uncached(path)
    if key is not None:
        with _CACHE_LOCK:
            hit = _ZIP_PREFIX_CACHE.get(path)
            if hit and hit[0] == key:
                return hit[1]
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
            # 第一优先：从 EOCD 反推 ZIP 起点，能精确定位长前缀或自解压包。
            tail = min(size, 65557)  # 64 KiB + EOCD 大小
            f.seek(size - tail)
            data = f.read()
            idx = data.rfind(b"PK\x05\x06")
            if idx >= 0 and idx + 22 <= len(data):
                eocd_abs = size - tail + idx
                cd_size, cd_off = struct.unpack_from("<II", data, idx + 12)
                if cd_size != 0xFFFFFFFF and cd_off != 0xFFFFFFFF:  # ZIP64 另走回退
                    prefix = eocd_abs - cd_size - cd_off
                    if 0 <= prefix < size:
                        f.seek(prefix)
                        if f.read(4) in (b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08"):
                            return prefix
            # 回退：MP4/MOV/HEIC 等 ISO BMFF 头伪装（如 .mp4 实为 ZIP）。
            # 这类文件把 ZIP 藏在伪造的 ftyp/free box 之后，EOCD 的偏移
            # 也可能被改写，EOCD 反推会失败；此时从头部有界扫描 PK 本地头。
            # 先确认尾部确有 EOCD，避免普通 MP4 里的偶然 PK 字节被误判成 ZIP。
            f.seek(0)
            head = f.read(64)
            if len(head) >= 12 and head[4:8] == b"ftyp" and b"PK\x05\x06" in data:
                # 从头重新扫描：上面读 head 已把指针推到偏移 64，
                # 不重置会错过紧随 ftyp/free 之后的 PK 本地头。
                f.seek(0)
                limit = min(size, MP4_ZIP_SCAN_LIMIT)
                block = 1024 * 1024
                overlap = 3
                prev_tail = b""
                pos = 0
                while pos < limit:
                    chunk = f.read(min(block, limit - pos))
                    if not chunk:
                        break
                    data2 = prev_tail + chunk
                    base = pos - len(prev_tail)
                    hit = data2.find(b"PK\x03\x04")
                    if hit < 0:
                        hit = data2.find(b"PK\x05\x06")
                    if hit < 0:
                        hit = data2.find(b"PK\x07\x08")
                    if hit >= 0:
                        return base + hit
                    prev_tail = data2[-overlap:]
                    pos += len(chunk)
        return -1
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
        _unlink_quiet(tmp)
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
        _unlink_quiet(tmp)
        raise


# 带 EXE 启动段的自解压 RAR：标志常在 0x40000 附近，做一次有界扫描。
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
            # 回到文件开头重扫，保证偏移从 0 算起。
            f.seek(0)
            # 只读前 4 MiB 分块滑动查找，避免大文件整个读进内存。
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
                # 4.x 与 5.x 签名长度不同，取所有签名里最靠前的命中，
                # 否则可能定位到一个靠后的假偏移。
                hits = [base + data.find(sig) for sig in RAR_SIGNATURES if data.find(sig) >= 0]
                if hits:
                    return min(hits)
                prev_tail = data[-overlap:]
                pos += len(chunk)
    except OSError:
        pass
    return -1

def sfx_archive_path(path, job):
    """统一处理 ZIP / RAR 自解压包：返回 7-Zip 能直接识别的归档路径和类型。

    带前缀的 ZIP（自解压头、伪装成 MP4 等）7-Zip 和 Python zipfile 都能
    直接识别，不必像 RAR 那样复制整个文件剥掉前缀——大文件复制会带来数秒
    到数十秒的卡顿。这里保留探测与格式提示，但直接把原路径交给下游。
    """
    fmt = detect_format(path)
    if fmt == "zip":
        if zip_prefix_offset(path) > 0:
            # 不再剥前缀：7-Zip 能自行补偿 ZIP 内部偏移，zipfile 也支持前置数据。
            return path, "zip"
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
    # 真正的 ZIP（含带前缀的）不算格式不符。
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

def probe_archive(path, uid=None):
    """按文件头探测能否作为压缩包打开，失败返回可直接展示的中文提示。

    与列目录一致做读权限校验，避免借探测接口猜他人目录下的文件。
    """
    path = safe_path(path, must_exist=True)
    if acl_denied(path, uid):
        raise ValueError("当前用户没有读取该文件的权限")
    if os.path.isdir(path):
        raise ValueError("这是一个文件夹，不是压缩包")
    fmt, from_suffix = detect_with_fallback(path)
    if not fmt:
        raise ValueError("无法识别该文件为压缩包（按文件头和扩展名都没有匹配到已知压缩格式），已中止操作")
    result = {"path": path, "format": fmt, "zip": is_zip(path) or fmt == "zip"}
    if from_suffix:
        # 魔数没认出但后缀匹配：允许打开，并告知是按后缀尝试的。
        result["fromSuffix"] = True
        result["notice"] = "文件头未能识别格式，已按扩展名尝试作为 %s 打开；若打开失败请确认文件格式。" % fmt
    return result

def assert_archive(path):
    """打开/解压前统一校验，非压缩包抛出可直接展示的中文错误。

    返回 True 表示格式靠后缀兜底推断，调用方据此强制 7-Zip 类型并提示。
    """
    fmt, from_suffix = detect_with_fallback(path)
    if not fmt:
        raise ValueError("无法识别该文件为压缩包（按文件头和扩展名都没有匹配到已知压缩格式），已中止操作")
    return from_suffix

def do_list(job, params):
    path = safe_path(params.get("path"), must_exist=True)
    uid = params.get("uid")
    if acl_denied(path, uid):
        raise ValueError("当前用户没有读取该文件的权限")
    from_suffix = assert_archive(path)
    mismatch = detect_mislabeled(path)
    if mismatch:
        raise ValueError(mismatch)
    codec = params.get("codepage") or ""
    lpassword = params.get("password") or ""
    pwd_encoding = (params.get("passwordEncoding") or "").strip()
    # AES ZIP 按指定编码派生密钥，7z -p 固定 UTF-8 会误报密码错误；
    # WinZip AES 文件名头部是明文，用 zipfile 直接列目录（具体构建需实测）。
    aes_entries = None
    if (lpassword and pwd_encoding.lower() not in ("utf-8", "utf8", "auto")
            and is_zip(path)):
        try:
            with zipfile.ZipFile(path) as zf:
                aes_entries = [{
                    "Path": zi.filename,
                    "Size": str(zi.file_size),
                    "Folder": zi.is_dir(),
                    "Attributes": "D" if zi.is_dir() else "",
                } for zi in zf.infolist()]
        except (OSError, zipfile.BadZipFile, RuntimeError):
            aes_entries = None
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
        elif from_suffix:
            # 后缀兜底时强制 7-Zip 按该类型试，失败就明确报错。
            forced_type = sevenz_type_for(detect_with_fallback(path)[0])
            if forced_type:
                largs.insert(1, "-t%s" % forced_type)
        largs += ["--", zpath]
        # 某些构建从首卷定位后续分卷会失败，拼成完整归档再试。
        rc, out = run7z(largs, job=job, capture_log=False)
        if rc != 0 and _looks_like_split_failure(path, out):
            try:
                merged = materialize_split_archive(path, job)
            except ValueError as exc:
                raise ValueError(str(exc)) from None
            largs[-1] = merged
            rc, out = run7z(largs, job=job, capture_log=False)
    lowered = (out or "").lower()
    if aes_entries is None and ("enter password" in lowered or "wrong password" in lowered):
        raise PasswordRequired("该压缩包已加密（含文件名），需要密码才能列出内容")
    if aes_entries is not None:
        parsed = aes_entries
    else:
        parsed = parse_7z_listing(out)
        if rc != 0 and not parsed:
            # 魔数与后缀都走不通时给明确的「非压缩包」提示。
            if from_suffix and "is not archive" in lowered:
                raise ValueError("无法识别该文件为压缩包（按文件头和扩展名尝试均未能打开），已中止操作")
            raise RuntimeError("7-Zip 无法读取压缩包（可能需要密码或分卷不完整）")
    entries = parsed
    # 无法解码的名称按所选代码页以文本回传。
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
        "fromSuffix": from_suffix,
        "notice": ("文件头未能识别格式，已按扩展名尝试作为 %s 打开；若打开失败请确认文件格式。" % detect_with_fallback(path)[0]) if from_suffix else "",
    }

class ExtractLimitExceeded(RuntimeError):
    """解压后体积或压缩比超过上限。"""

def _human_bytes(n):
    """把字节数转成易读的体积文本，用于体积超限提醒。"""
    v = float(n)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if v < 1024 or unit == "TiB":
            return "%.1f %s" % (v, unit) if unit != "B" else "%d B" % int(v)
        v /= 1024

class SizeConfirmRequired(RuntimeError):
    """解压体积超过上限，等待用户确认是否继续；携带估算体积供界面展示。"""
    def __init__(self, size_bytes):
        self.size_bytes = size_bytes
        super().__init__("解压后体积约 %s，超过 %s 上限，已暂停。是否继续解压？"
                         % (_human_bytes(size_bytes), _human_bytes(EXTRACT_MAX_BYTES)))

def _extract_guard(state, plain_bytes, packed_bytes):
    """累计解出字节与压缩比，超限立即中止，防止压缩炸弹写满磁盘。

    packed 口径是每个成员只累加一次 compress_size（由调用方传 0 表示已计入）。
    state["size_confirmed"] 为真时跳过体积上限（用户已确认），压缩比守卫仍保留。
    """
    if packed_bytes:
        state["packed"] += packed_bytes
    state["plain"] += plain_bytes
    if not state.get("size_confirmed") and state["plain"] > EXTRACT_MAX_BYTES:
        raise SizeConfirmRequired(state["plain"])
    if state["packed"] > 0 and state["plain"] > state["packed"] * EXTRACT_MAX_RATIO:
        raise ExtractLimitExceeded("压缩比异常（疑似压缩炸弹），已中止")

def extract_zip_with_codec(job, path, dest, codec, members=None, overwrite=True,
                            auto_rename=False, size_confirmed=False):
    """用 Python 解压旧式编码的 ZIP，并修复成员名称。"""
    os.makedirs(dest, exist_ok=True)
    with zipfile.ZipFile(path) as _zf:
        _need = sum(i.file_size for i in _zf.infolist() if not i.is_dir())
    if not size_confirmed and _need > EXTRACT_MAX_BYTES:
        raise SizeConfirmRequired(_need)
    _check_free_space(dest, _need, job=job)
    wanted = None
    if members:
        # 原始 7-Zip 名称与修复后名称都接受。
        wanted = set()
        for m in members:
            wanted.add(m)
            wanted.add(fix_name(m, codec, from_bytes=True))
    count = 0
    skipped = 0
    limit_state = {"plain": 0, "packed": 0, "size_confirmed": size_confirmed}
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
                    # 自动重命名：另存「名字_1」，已有同名文件不动。
                    target = unique_target(target)
                    job["log"].append("已改名写入 %s" % os.path.relpath(target, dest))
                elif not overwrite and os.path.exists(target):
                    skipped += 1
                    job["log"].append("跳过已存在 %s" % name)
                    continue
                with zf.open(zi) as src, open(target, "wb") as dst:
                    while True:
                        block = src.read(1024 * 1024)
                        if not block:
                            break
                        _extract_guard(limit_state, len(block),
                                       zi.compress_size if dst.tell() == 0 else 0)
                        dst.write(block)
                # 只把真实文件计入数量，目录条目不算解压出来的文件。
                count += 1
            job["progress"] = min(99, int(idx * 100 / total))
            job["log"].append("解出 %s" % name)
    if members and not count and not skipped:
        # 选中的名字一个都没对上：报错而不是悄悄返回 0 个文件。
        raise RuntimeError(
            "没有匹配到选中的文件（文件名编码可能不对）。请在「文件名编码」里选择正确的编码后重新打开，再勾选解压。")
    return count, skipped

# WinZip AES 解压（按指定编码派生密码，7-Zip 无法处理）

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

def _aes_expand_key(key):
    """AES 密钥扩展：支持 128/192/256 位，返回 (扩展字, 轮数)。"""
    nk = len(key) // 4
    if nk not in (4, 6, 8):
        raise ValueError("不支持的 AES 密钥长度 %d 字节" % len(key))
    nr = nk + 6
    w = [list(key[4 * i:4 * i + 4]) for i in range(nk)]
    rcon = 1
    for i in range(nk, 4 * (nr + 1)):
        t = list(w[i - 1])
        if i % nk == 0:
            t = [_AES_SBOX[b] for b in (t[1:] + t[:1])]
            t[0] ^= rcon
            rcon = _xtime(rcon)
        elif nk > 6 and i % nk == 4:   # 仅 AES-256 需要这一步
            t = [_AES_SBOX[b] for b in t]
        w.append([w[i - nk][j] ^ t[j] for j in range(4)])
    return w, nr

def _aes_encrypt_block(w, block, nr):
    """用扩展后的密钥加密单个 16 字节分组。"""
    s = list(block)

    def ark(rnd):
        for c in range(4):
            for r in range(4):
                s[r + 4 * c] ^= w[rnd * 4 + c][r]

    ark(0)
    for rnd in range(1, nr):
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
    ark(nr)
    return bytes(s)

_OPENSSL_CACHE = [None]

def _find_openssl():
    if _OPENSSL_CACHE[0] is None:
        _OPENSSL_CACHE[0] = shutil.which("openssl") or ""
    return _OPENSSL_CACHE[0] or None

class _EvpAes:
    """用 ctypes 调 libcrypto 的 EVP 做 AES-ECB，支持 128/192/256，优先用进程内已加载符号。"""

    _LIB_NAMES = (
        None,                    # 当前进程（内置 runtime 的静态 OpenSSL）
        "libcrypto.so.3", "libcrypto.so.1.1", "libcrypto.so",
        "libcrypto.dylib", "libcrypto.3.dylib", "libcrypto.1.1.dylib",
    )

    def __init__(self, lib):
        self.lib = lib
        self._ctx_new = lib.EVP_CIPHER_CTX_new
        self._ctx_free = lib.EVP_CIPHER_CTX_free
        self._ciphers = {
            16: lib.EVP_aes_128_ecb,
            24: lib.EVP_aes_192_ecb,
            32: lib.EVP_aes_256_ecb,
        }
        for fn in self._ciphers.values():
            fn.restype = ctypes.c_void_p
        self._init = lib.EVP_EncryptInit_ex
        self._pad = lib.EVP_CIPHER_CTX_set_padding
        self._update = lib.EVP_EncryptUpdate
        self._final = lib.EVP_EncryptFinal_ex
        self._ctx_new.restype = ctypes.c_void_p
        self._ctx_free.argtypes = [ctypes.c_void_p]
        self._init.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p,
                               ctypes.c_char_p, ctypes.c_void_p]
        self._pad.argtypes = [ctypes.c_void_p, ctypes.c_int]
        self._update.argtypes = [ctypes.c_void_p, ctypes.c_void_p,
                                 ctypes.POINTER(ctypes.c_int), ctypes.c_void_p,
                                 ctypes.c_int]
        self._final.argtypes = [ctypes.c_void_p, ctypes.c_void_p,
                                ctypes.POINTER(ctypes.c_int)]

    def encrypt(self, key, data):
        cipher_fn = self._ciphers.get(len(key))
        if cipher_fn is None:
            raise ValueError("不支持的 AES 密钥长度 %d" % len(key))
        ctx = self._ctx_new()
        if not ctx:
            raise RuntimeError("EVP_CIPHER_CTX_new failed")
        try:
            # 缓冲区留整块余量；无填充时输出长度等于输入。
            out = ctypes.create_string_buffer(len(data) + 16)
            n1 = ctypes.c_int(0)
            n2 = ctypes.c_int(0)
            if self._init(ctx, cipher_fn(), None, key, None) != 1:
                raise RuntimeError("EVP_EncryptInit_ex failed")
            self._pad(ctx, 0)
            self._update(ctx, out, ctypes.byref(n1), data, len(data))
            self._final(ctx, ctypes.byref(out, n1.value), ctypes.byref(n2))
# 个别 OpenSSL 忽略 set_padding(0) 补一整块；ECB 分组独立，丢掉即可。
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
    """AES-ECB 加密（长度须为 16 的倍数）；pycryptodome → EVP → openssl → 纯 Python 逐级降级。"""
    bits = len(key) * 8
    if bits not in (128, 192, 256):
        raise ValueError("不支持的 AES 密钥长度 %d 字节" % len(key))
    if _PyCryptoAES is not None:
        with _CACHE_LOCK:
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
            # EVP 可能不兼容，标记失败并永久回退。
            global _EVP_AES_FAILED
            _EVP_AES_FAILED = True
    openssl = _find_openssl()
    if openssl:
        try:
            r = subprocess.run([openssl, "enc", "-aes-%d-ecb" % bits, "-K", key.hex(), "-nopad"],
                               input=data, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                               timeout=120)
            if r.returncode == 0 and len(r.stdout) == len(data):
                return r.stdout
        except Exception:
            pass
    w, nr = _aes_expand_key(key)
    out = bytearray(len(data))
    for off in range(0, len(data), 16):
        out[off:off + 16] = _aes_encrypt_block(w, data[off:off + 16], nr)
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
            # 大整数整块异或，比逐字节快一个数量级，结果一致。
            xored = int.from_bytes(chunk, "big") ^ int.from_bytes(self.buf[:take], "big")
            out[pos:pos + take] = xored.to_bytes(take, "big")
            self.buf = self.buf[take:]
            pos += take
        return bytes(out)

def _parse_aes_extra(extra):
    """解析 AES 扩展字段 0x9901，返回 (vendor_version, strength, actual_method)。"""
    i = 0
    while i + 4 <= len(extra):
        hid, sz = struct.unpack_from("<HH", extra, i)
        if hid == 0x9901 and sz >= 7:
            d = extra[i + 4:i + 4 + sz]
            if d[2:4] != b"AE":
                return None
            return struct.unpack_from("<H", d, 0)[0], d[4], struct.unpack_from("<H", d, 5)[0]
        i += 4 + sz
    return None

def extract_zip_aes(job, path, dest, password, encoding, members=None, overwrite=True,
                    codec="", auto_rename=False, size_confirmed=False):
    """自行实现 WinZip AES 解密：7-Zip 的 -p 只按 UTF-8 处理密码。"""
    try:
        pwbytes = password.encode(encoding)
    except (UnicodeEncodeError, LookupError):
        raise ValueError("密码编码 %s 无效或无法表示输入的密码" % encoding)
    name_codec = codec or encoding
    os.makedirs(dest, exist_ok=True)
    _need = sum(i.file_size for i in zipfile.ZipFile(path).infolist() if not i.is_dir())
    if not size_confirmed and _need > EXTRACT_MAX_BYTES:
        raise SizeConfirmRequired(_need)
    _check_free_space(dest, _need, job=job)
    wanted = set()
    if members:
        for m in members:
            wanted.add(m)
            wanted.add(fix_name(m, name_codec, from_bytes=True))
    count, skipped = 0, 0
    chunk = 1024 * 1024
    limit_state = {"plain": 0, "packed": 0, "size_confirmed": size_confirmed}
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
                # 名称可能是 UTF-8（未置 0x800）或旧式代码页。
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
                    # 自动重命名：另存「名字_1」，已有文件不动。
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
                        while True:
                            block = src.read(chunk)
                            if not block:
                                break
                            _extract_guard(limit_state, len(block),
                                           zi.compress_size if dst.tell() == 0 else 0)
                            dst.write(block)
                    count += 1
                else:
                    vendor, strength, actual_method = aes
                    # WinZip AES：strength 1/2/3 = AES-128/192/256，salt 8/12/16 字节。
                    if strength not in (1, 2, 3):
                        raise RuntimeError(
                            "成员 %s 的 AES 强度不受支持（strength=%d）" % (name, strength))
                    if actual_method != 8:
                        raise RuntimeError(
                            "成员 %s 的压缩方式不受支持（method=%d）" % (name, actual_method))
                    keylen = 8 * (strength + 1)   # 1/2/3 → 16/24/32 字节
                    salt_len = 4 * (strength + 1) # 1/2/3 → 8/12/16 字节
                    # 长度以中央目录为准，兼容 data descriptor（本地头 csize 为 0）。
                    data_len = zi.compress_size - (12 + salt_len)
                    if zi.compress_size < 12 + salt_len or data_len < 0:
                        raise RuntimeError("成员 %s 的加密数据过短" % name)
                    salt = f.read(salt_len)
                    verifier = f.read(2)
                    derived = hashlib.pbkdf2_hmac("sha1", pwbytes, salt, 1000,
                                                  2 * keylen + 2)
                    if not hmac.compare_digest(derived[2 * keylen:], verifier):
                        raise PasswordRequired(
                            "密码错误（按 %s 编码派生），请确认密码和编码" % encoding)
                    key, mac = derived[:keylen], derived[keylen:2 * keylen]
                    ctr = _AES_CTR(key)
                    hm = hmac.new(mac, digestmod=hashlib.sha1)
                    dec = zlib.decompressobj(-15)
                    crc_calc, written = 0, 0
                    remaining = data_len
                    # 先写同目录临时文件，校验全通过再原子替换，
                    # 否则失败会留下部分明文并毁掉原文件。
                    target_dir = os.path.dirname(target) or "."
                    fd, tmp_target = tempfile.mkstemp(prefix=".YuZip-aes-", dir=target_dir)
                    job.setdefault("tempfiles", []).append(tmp_target)
                    _temp_journal_add(tmp_target)
                    try:
                        with os.fdopen(fd, "wb") as dst:
                            while remaining > 0:
                                n = min(chunk, remaining)
                                block = f.read(n)
                                if len(block) != n:
                                    raise RuntimeError("成员 %s 数据不完整" % name)
                                # WinZip AES 规定 HMAC 覆盖密文。
                                hm.update(block)
                                plain_ct = ctr.decrypt(block)
                                out = dec.decompress(plain_ct)
                                if out:
                                    _extract_guard(limit_state, len(out), n)
                                    dst.write(out)
                                    crc_calc = zlib.crc32(out, crc_calc)
                                    written += len(out)
                                remaining -= n
                            tail = dec.flush()
                            if tail:
                                _extract_guard(limit_state, len(tail), 0)
                                dst.write(tail)
                                crc_calc = zlib.crc32(tail, crc_calc)
                                written += len(tail)
                            auth = f.read(10)
                            if len(auth) != 10 or not hmac.compare_digest(hm.digest()[:10], auth):
                                raise RuntimeError("成员 %s 的 HMAC 校验失败（数据可能损坏）" % name)
                        # AE-2 的头部 CRC 字段固定为 0，完整性由 HMAC 保证，不比对真实 CRC。
                        crc_ok = (crc == 0) if vendor >= 2 else ((crc_calc & 0xffffffff) == crc)
                        if written != usize or not crc_ok:
                            raise RuntimeError("成员 %s 的大小或 CRC 校验失败" % name)
                        os.replace(tmp_target, target)
                        _temp_journal_remove(tmp_target)
                    except Exception:
                        # 校验失败或中断：丢临时文件，目标文件不动。
                        _unlink_quiet(tmp_target)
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
    out = _pump_pipeline(job, [p1, p2], stream=p2.stdout, collect=True)
    if job.get("cancelled"):
        raise RuntimeError("任务已取消")
    return out

def extract_tar_stream(job, path, dest, members, overwrite, threads, password, codec="",
                       existing=None, auto_rename=False, size_confirmed=False):
    """解压 tar.gz 等单流归档；指定成员时先展开到临时目录再移动。"""
    # 按成员解压需中间落地，此路径不支持密码；
    # 不该因为会话里有残留密码就误拒绝。
    if password and members:
        raise ValueError("%s 不支持带密码按成员解压，请先解压整个流或改用 7z/zip" % os.path.basename(path))
    # 解压前按 tar 成员估算总体积并检查链接/危险路径；与 7z 主路径守卫保持一致。
    # 同时拿到成员列表，统计归档内文件数以识别被跳过的同名冲突。
    _tar_total, tar_entries = _tar_stream_size_guard(path, job=job, size_confirmed=size_confirmed)
    _check_free_space(dest, _tar_total, job=job)
    tar_files = sum(1 for e in tar_entries if not e.get("Folder")) if tar_entries else None
    if members:
        tar_files = len(members)
    p1 = subprocess.Popen([SEVENZ, "x", "-y", "-so", path], stdin=subprocess.DEVNULL,
                          stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    if members:
        staged = tempfile.mkdtemp(prefix="YuZip-tar-")
        # -snl -snh：链接成员原样记录而不解成真实文件，防止逃逸。
        stage = subprocess.Popen([SEVENZ, "x", "-si", "-ttar", "-y", "-snl", "-snh", "-o%s" % staged],
                                 stdin=p1.stdout, stdout=subprocess.DEVNULL,
                                 stderr=subprocess.DEVNULL)
        p1.stdout.close()
        job["procs"] = [p1, stage]
        job["proc"] = stage
        try:
            _pump_pipeline(job, [p1, stage])
        except RuntimeError:
            shutil.rmtree(staged, ignore_errors=True)
            raise
        if job.get("cancelled"):
            shutil.rmtree(staged, ignore_errors=True)
            raise RuntimeError("任务已取消")
        if stage.returncode != 0:
            shutil.rmtree(staged, ignore_errors=True)
            raise RuntimeError("解压失败（退出码 %d）" % stage.returncode)
        # 暂存名是原始字节，须同样规范化才能匹配。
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
                        # 自动重命名：另存「名字_1」，已有同名文件不动。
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
            result["note"] = ("有 %d 个同名文件被跳过、原有文件保持不变；如需替换请勾选「覆盖已存在文件」" % skipped
                              if count else
                              "目标目录里已存在同名文件，已全部跳过；如需替换请勾选「覆盖已存在文件」")
        return result

    # 管道 -aos 对 tar 流无效，只按实际写出来核对。
    tar_before = _snapshot_entries(dest)
    # -snl -snh：链接成员原样记录而不解成真实文件，防止逃逸。
    args = ["x", "-si", "-ttar", "-y", "-snl", "-snh", "-o%s" % dest,
            "-mmt=%d" % threads if threads else "-mmt=on"]
    if auto_rename:
        args.append("-aou")   # 同名文件另存成「名字_1」，原文件不动
    elif not overwrite:
        args.append("-aos")   # 同名文件跳过，磁盘状态不变
    p2 = subprocess.Popen([SEVENZ] + args, stdin=p1.stdout, stdout=subprocess.PIPE,
                          stderr=subprocess.STDOUT, text=True, errors="surrogateescape")
    p1.stdout.close()
    job["procs"] = [p1, p2]
    job["proc"] = p2
    out = _pump_pipeline(job, [p1, p2], stream=p2.stdout, log=job["log"], collect=True)
    if job.get("cancelled"):
        raise RuntimeError("任务已取消")
    if p2.returncode != 0:
        lowered = out.lower()
        if "wrong password" in lowered or "enter password" in lowered:
            raise PasswordRequired("密码错误或压缩包已损坏，请检查密码后重试")
        raise RuntimeError("解压失败（退出码 %d）" % p2.returncode)
    # tar 流的 -aos 不生效，同名照样重写，按覆盖语义核对：
    # 磁盘看不出变化时以 7-Zip 统计的写入数为准。
    files_written, note = _written_stats(out, dest, tar_before, overwrite,
                                         archive_files=tar_files)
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
    """统计因同名冲突被自动改名的文件数。

    形如「名字_1」解压前不存在、又对应一个原本就存在的同名文件，据此识别。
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
    """记录目录树条目状态：文件记 (大小, mtime)，目录单独成集。

    以字节路径为键，避免非 UTF-8 成员名在比对时丢精度。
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

def _reported_files(out):
    """取 7-Zip 自己统计的「Files: N」，没有该行时返回 None。"""
    found = re.findall(r"^\s*Files:\s*(\d+)\s*$", out or "", re.M)
    return int(found[-1]) if found else None

def _already_present(dest, members, codec=""):
    """统计选中成员中解压前已存在的数量。

    「-aos 跳过」与「成员名对不上」都只输出 No files to process，靠它区分；
    成员名可能是修复名或原始字节，几种写法都试。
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

def _written_stats(out, dest, before, overwrite, members=None, already=0, archive_files=None):
    """核对是否真的写出内容，返回 (文件数, 提示语)。

    没写出时 7-Zip 也返回 0（名字不匹配／空包／-aos 全跳过），故按目录变化核对。
    archive_files 为归档内文件总数（不含目录），传入后可精确算出被跳过的同名冲突数。
    """
    files_before, dirs_before = before
    files_after, dirs_after = _snapshot_entries(dest)
    # 新增或 (大小, mtime) 变化的才算本次写出。
    written = sum(1 for path, state in files_after.items()
                  if files_before.get(path) != state)
    new_dirs = len(dirs_after - dirs_before)
    if written:
        # 归档文件数 - 实际写入数 = 被 -aos 跳过的冲突数（部分冲突时也要提示）。
        skipped = (archive_files - written) if archive_files is not None else 0
        if skipped > 0:
            return written, "有 %d 个同名文件被跳过、原有文件保持不变；如需替换请勾选「覆盖已存在文件」" % skipped
        return written, ""
    reported = _reported_files(out)
    # 跳过时只有 Files: 0，无匹配项则是 No files to process，
    # 据此区分「跳过」与「根本没解出东西」。
    no_match = "no files to process" in (out or "").lower()
    if overwrite and reported:
        # 覆盖会还原 mtime，磁盘比对无效，以 7-Zip 统计为准。
        return reported, ""
    if overwrite and reported is None and "everything is ok" in (out or "").lower():
        # 少数条目不打 Files 行，数量未知时不谎报 0。
        return None, "7-Zip 未报告文件数量"
    if members:
        # 成员本就在目录里则全跳过属正常，否则是名字没对上。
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
    from_suffix = assert_archive(path)
    mismatch = detect_mislabeled(path)
    if mismatch:
        raise ValueError(mismatch)
    # 长前缀自解压包 7-Zip 认不出，改对切出的副本操作。
    zpath, forced_type = sfx_archive_path(path, job)
    # 后缀兜底时强制按该类型解压，失败明确报错。
    if not forced_type and from_suffix:
        forced_type = sevenz_type_for(detect_with_fallback(path)[0])

    dest_arg = (params.get("dest") or "").strip()
    if dest_arg:
        dest = safe_path(dest_arg)
    else:
        # 建同名文件夹；去掉整个复合后缀（foo.tar.gz → foo）。
        base = os.path.basename(path)
        for suffix in (".tar.gz", ".tar.bz2", ".tar.xz", ".tar.zst", ".tgz", ".tbz2", ".txz"):
            if base.lower().endswith(suffix):
                base = base[: -len(suffix)]
                break
        else:
            base = os.path.splitext(base)[0]
        stem = base or "extracted"
        dest = safe_path(os.path.join(os.path.dirname(path), stem))
    # dest 即用户选定的输出目录（文件直接写入其中）；acl_denied 的 write
    # 模式内部会用 nearest_existing 上溯到最近存在的目录，故传 dest 同时
    # 覆盖「目录已存在」与「待新建」两种情况，不能错查它的父目录。
    if acl_denied(dest, uid, "write"):
        raise ValueError("当前用户没有写入目标目录的权限")

    # 目标被同名文件占着时 makedirs 会抛错，7-Zip 无从处理；
    # 换不冲突的目录名，不动用户已有的文件（覆盖模式也不能删）。
    if os.path.exists(dest) and not os.path.isdir(dest):
        # 候选名是目录时直接用，解进已有目录属正常。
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
            if acl_denied(dest, uid, "write"):
                raise ValueError("当前用户没有写入目标目录的权限")

    codec = params.get("codepage") or ""
    password = params.get("password") or ""
    pwd_encoding = params.get("passwordEncoding") or ""
    size_confirmed = bool(params.get("sizeConfirmed"))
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
    # 记录目录原有文件：乱码修复只看新增，产出核对也以此为基线。
    before_state = _snapshot_entries(dest)
    existing_before = set(before_state[0]) | before_state[1]
    # 记录哪些目标文件已存在，区分跳过与名称对不上。
    already = _already_present(dest, members, codec) if members else 0
    recheck_path(dest)
    os.makedirs(dest, exist_ok=True)

    # 部分构建从首卷定位后续分卷会失败，数字分卷先拼成完整归档。
    if split_volume_parts(path):
        zpath = materialize_split_archive(path, job)

    # 非 UTF-8 密码编码自行派生密钥，须在代码页探测前。
    if (password and pwd_encoding
            and pwd_encoding.lower() not in ("utf-8", "utf8", "auto")
            and is_zip(zpath)):
        count, skipped = extract_zip_aes(
            job, zpath, dest, password, pwd_encoding, members, overwrite, codec,
            auto_rename, size_confirmed)
        result = {"dest": dest, "files": count, "skipped": skipped,
                  "method": "zipfile-aes", "passwordEncoding": pwd_encoding}
        if codec and codec.lower() not in ("utf-8", "utf8", "auto"):
            result["filenameEncoding"] = codec
        notes = []
        if auto_rename:
            auto_note = _auto_rename_note(before_state, dest)
            if auto_note:
                notes.append(auto_note)
        if skipped:
            notes.append(("有 %d 个同名文件被跳过、原有文件保持不变；如需替换请勾选「覆盖已存在文件」" % skipped
                          if count else
                          "目标目录里已存在同名文件，已全部跳过；如需替换请勾选「覆盖已存在文件」"))
        if notes:
            result["note"] = "；".join(notes)
        return result

    # 旧式代码页修复路径：仅限 ZIP，且无密码（zipfile 无法解密）。
    auto_cp = False
    if not codec and not password and zip_needs_codepage(zpath, password):
        # 未选代码页但输出乱码时猜 GBK，并告知用户。
        codec, auto_cp = "gbk", True
    if codec and is_zip(zpath) and not password and codec.lower() not in ("utf-8", "utf8", "auto"):
        count, skipped = extract_zip_with_codec(job, zpath, dest, codec, members, overwrite,
                                                auto_rename, size_confirmed)
        result = {"dest": dest, "files": count, "skipped": skipped, "method": "zipfile-codepage",
                  "filenameEncoding": codec}
        notes = []
        if auto_cp:
            notes.append("文件名非 UTF-8，已自动按 GBK 还原；若不是中文乱码，请手动选择正确编码后重试")
        if auto_rename:
            auto_note = _auto_rename_note(before_state, dest)
            if auto_note:
                notes.append(auto_note)
        if skipped:
            notes.append(("有 %d 个同名文件被跳过、原有文件保持不变；如需替换请勾选「覆盖已存在文件」" % skipped
                          if count else
                          "目标目录里已存在同名文件，已全部跳过；如需替换请勾选「覆盖已存在文件」"))
        if notes:
            result["note"] = "；".join(notes)
        return result

    wrapper = tar_wrapper(path)
    if wrapper:
        return extract_tar_stream(job, path, dest, members, overwrite, threads, password, codec,
                                  existing_before, auto_rename, size_confirmed)

    # -snl/-snh：链接成员原样记录而非解成真实文件，配合列表扫描拒绝链接。
    args = ["x", "-snl", "-snh", "-mmt=%d" % threads if threads else "-mmt=on", "-o%s" % dest]
    if password:
        args.append("-p%s" % password)
    if auto_rename:
        args.append("-aou")  # 同名文件另存成「名字_1」，原文件不动
    elif not overwrite:
        args.append("-aos")  # 跳过磁盘上已存在的文件
    if forced_type:
        args.insert(1, "-t%s" % forced_type)  # 剥离前缀后强制指定真实归档类型
# 只用一个 --：其后第一个文件名是归档本身，成员过滤器跟在后面。
    # 解压前先按 -slt 列表估算总体积并检查成员安全性，同时拿到成员列表以统计冲突。
    _total, entries = _archive_size_guard(zpath, job=job, password=password, forced_type=forced_type,
                                          size_confirmed=size_confirmed)
    _check_free_space(dest, _total, job=job)
    # 归档内文件总数（不含目录），用于精确计算被跳过的同名文件数。
    archive_files = sum(1 for e in entries if not e.get("Folder")) if entries else None
    if members:
        # 按成员解压时只有选中的成员会被写入，总数应以选中数为准。
        archive_files = len(members)
    args += ["--", zpath]
    if members:
        args += member_filters(members, codec)
    rc, out = run7z(args, job=job)
    if rc != 0:
        lowered = (out or "").lower()
        if from_suffix and "is not archive" in lowered:
            raise ValueError("无法识别该文件为压缩包（按文件头和扩展名尝试均未能打开），已中止操作")
        if "wrong password" in lowered or "enter password" in lowered or "data error" in lowered:
            raise PasswordRequired("密码错误或压缩包已损坏，请检查密码后重试")
        raise RuntimeError("解压失败（退出码 %d）。若因文件名乱码，请在列表中切换编码后重试；若因加密请填写密码。" % rc)
    # 没写出文件时也返回 0，须按目录实际变化核对，
    # 否则会把没解出任何东西的任务报成成功。
    files_written, note = _written_stats(out, dest, before_state, overwrite, members, already,
                                         archive_files)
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
        _unlink_quiet(os.path.join(directory, name))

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

# 进程内已占用的输出名（绝对路径）。所有任务都在本进程执行，内存集合足够。
_CLAIMED_OUTPUTS = set()

def _claim_output(out):
    """占用输出名，成功返回规范路径；已被占用返回 None。"""
    key = os.path.realpath(out)
    with OUTPUT_NAME_LOCK:
        if key in _CLAIMED_OUTPUTS:
            return None
        _CLAIMED_OUTPUTS.add(key)
        return key

def _release_claim(key):
    if key:
        with OUTPUT_NAME_LOCK:
            _CLAIMED_OUTPUTS.discard(key)

def _resolve_out_conflict(out, overwrite, auto_rename, job=None):
    """处理输出文件（含旧分卷）已存在的情况。

    未勾覆盖直接拒绝，绝不悄悄替换用户文件；勾了自动重命名则换名并返回说明。
    同时原子占用输出名，防止并发任务互覆盖。
    """
    if auto_rename:
        # 改名只针对主文件名，分卷后缀由 7-Zip 拼接。
        # 磁盘上已有同名（含分卷）或被并发任务占用都要顺延。
        candidate = out
        number = 0
        while True:
            marker = None
            if not os.path.exists(_first_volume(candidate)):
                marker = _claim_output(candidate)
            if marker is not None:
                if job is not None:
                    job["_claim"] = marker
                if candidate != out:
                    return candidate, "输出文件已存在，本次另存为 %s" % os.path.basename(candidate)
                return candidate, ""
            folder, name = os.path.split(out)
            stem, ext = os.path.splitext(name)
            number += 1
            candidate = os.path.join(folder, "%s_%d%s" % (stem, number, ext))
    if not os.path.exists(_first_volume(out)):
        marker = _claim_output(out)
        if marker is not None and job is not None:
            job["_claim"] = marker
            return out, ""
        # 名字被并发任务占用：当作已存在处理。
        if not overwrite:
            raise ValueError("输出文件正在被另一个任务写入: %s；请稍后重试" % os.path.basename(out))
    if overwrite:
        marker = _claim_output(out)
        # 名字被并发任务占用时 _claim_output 返回 None，不能再静默覆盖写入。
        if marker is None:
            raise ValueError("输出文件正在被另一个任务写入: %s；请稍后重试或开启自动重命名" %
                             os.path.basename(out))
        if job is not None:
            job["_claim"] = marker
        return out, ""
    raise ValueError("输出文件已存在: %s；如需替换请勾选「覆盖已有文件」，"
                     "或勾选「自动重命名」另存一份" % os.path.basename(out))

def archive_format_capabilities(fmt):
    """给前端置灰用的格式能力，与 do_archive 的实际分支保持一致。"""
    base = (fmt or '').strip().lower()
    zip_like = ('zip', 'jar', 'whl', 'apk', 'epub', 'docx', 'xlsx', 'pptx', 'odt', 'ods', 'odp')
    volume_formats = ('7z', 'tar.gz', 'tgz', 'tar.bz2', 'tbz2', 'tar.xz', 'txz') + zip_like
    # 7-Zip 对 tar/gzip/bzip2/xz 的 -p 静默忽略（压出来仍是明文），
    # 仅 7z（-mhe=on 连名加密）与 ZIP（自研 AES）真加密。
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
    """把临时名归档及分卷换成正式名。

    a 命令只往已有归档追加、旧内容会残留，故先写临时名再整体替换，中途失败旧包完好；
    新包分卷更少时清掉多出的旧分卷。
    """
    directory = os.path.dirname(final) or "."
    tbase = os.path.basename(temp)
    fbase = os.path.basename(final)
    _, tnames = _output_names(temp)
    # 替换前先备份所有旧分卷；任一分卷替换失败就整体回滚，
    # 避免留下半新半旧的包（核对数据一致性比省几次 rename 更重要）。
    _, old_names = _output_names(final)
    backups = {}
    for name in old_names:
        src = os.path.join(directory, name)
        if not os.path.exists(src):
            continue
        fd, bak = tempfile.mkstemp(prefix=".YuZip-bak-", dir=directory)
        os.close(fd)
        os.replace(src, bak)
        backups[name] = bak
    kept = set()
    failed = []
    try:
        for name in tnames:
            rest = name[len(tbase):]
            src = os.path.join(directory, name)
            if not os.path.exists(src):
                continue
            try:
                os.replace(src, os.path.join(directory, fbase + rest))
                kept.add(fbase + rest)
            except OSError as e:
                failed.append("%s: %s" % (name, e))
        if failed:
            raise RuntimeError("归档已生成，但替换正式文件名失败（%s）；旧文件已保留，请检查目录权限后重试" %
                               "；".join(failed[:5]))
    except Exception:
        # 回滚：新文件删掉，旧文件从备份还原；任何失败都必须报错并保留 bak。
        rollback_errors = []
        for name in kept:
            try:
                os.unlink(os.path.join(directory, name))
            except OSError as e:
                rollback_errors.append("清理 %s 失败: %s" % (name, e))
        for name, bak in backups.items():
            try:
                os.replace(bak, os.path.join(directory, name))
            except OSError as e:
                rollback_errors.append("还原 %s 失败（备份仍在 %s）: %s" % (name, bak, e))
        if rollback_errors:
            raise RuntimeError("替换失败且回滚不完整（%s）；备份文件仍在，请人工检查" %
                               "；".join(rollback_errors[:5])) from None
        raise
    else:
        for bak in backups.values():
            _unlink_quiet(bak)
    return final

def archive_default_name(sources, fmt):
    """输出为目录时按首个源名生成的归档名，规则与前端默认名一致。"""
    first = sources[0] if sources else ""
    if first.endswith("/") or first.endswith(os.sep):
        stem = "archive"
    else:
        stem = re.sub(r"\.[^.]+$", "", os.path.basename(first)) or "archive"
    return "%s.%s" % (stem, fmt)

def do_archive(job, params):
    """任务入口：无论成功、失败还是取消，都释放输出名占用。"""
    try:
        return _do_archive_impl(job, params)
    finally:
        _release_claim(job.pop("_claim", None))

def _do_archive_impl(job, params):
    sources = params.get("sources") or []
    if not isinstance(sources, list) or not sources:
        raise ValueError("请至少选择一个文件或目录")
    sources = [safe_path(p, must_exist=True) for p in sources]
    uid = params.get("uid")
    for p in sources:
        if acl_denied(p, uid, "read"):
            raise ValueError("当前用户没有读取源文件的权限: %s" % p)
    fmt = params.get("fmt") or "7z"
    # fmt 会拼进输出文件名，只接受标识符式格式名，拦住路径跳转。
    if not re.match(r"^[A-Za-z0-9][A-Za-z0-9._+-]*$", fmt) or ".." in fmt:
        raise ValueError("无效的压缩格式: %s" % fmt)
    raw_out = params.get("output") or ""
    out = safe_path(raw_out)
    # 输出给的是目录时按源名自动补归档名，兼容以 / 结尾的输入。
    if raw_out.rstrip().endswith(("/", os.sep)) or os.path.isdir(out):
        out = safe_path(os.path.join(out, archive_default_name(sources, fmt)))
    if acl_denied(os.path.dirname(out) or out, uid, "write"):
        raise ValueError("当前用户没有写入输出目录的权限")
    # 输出冲突先改名再决定覆盖；须早于 _preexisting 记录，
    # 否则新名字会被当旧文件保护起来。
    auto_rename = bool(params.get("autoRename"))
    overwrite = bool(params.get("overwrite"))
    out, note = _resolve_out_conflict(out, overwrite, auto_rename, job)
    # 覆盖时先写临时名再整体替换，中途失败旧包完好。
    final_out = out
    if overwrite and not auto_rename:
        out = os.path.join(os.path.dirname(out) or ".",
                           ".YuZip-over-%s-%s" % (job["id"], os.path.basename(out)))
        # 记入 tempfiles：失败/取消时 worker 兜底删除；成功路径已被改名替换，清理是空操作。
        job.setdefault("tempfiles", []).append(out)
        _temp_journal_add(out)

    def _finish(result):
        """收尾：覆盖模式把临时归档换成正式名字，并把说明挂上。"""
        if out != final_out:
            _promote_output(out, final_out)
            _temp_journal_remove(out)
            result["output"] = final_out
        if note:
            result["note"] = note
        return result

    # 记录运行前已存在的输出/分卷，失败时不误删旧文件。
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
    fmt = params.get("fmt") or "7z"
    # 非 zip 的自定义密码编码未实现，提前拦住说明原因。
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
    # 密码编码仅自研 AES ZIP 写入器支持，-p 固定按 UTF-8。
    pwd_encoding = (params.get("passwordEncoding") or "").strip()
    if pwd_encoding.lower() in ("utf-8", "utf8", "auto"):
        pwd_encoding = ""
    parent = os.path.dirname(out)
    if parent:
        recheck_path(parent)
        os.makedirs(parent, exist_ok=True)

    common = ["-mx=%d" % level, "-mmt=%d" % threads if threads else "-mmt=on"]
    if password:
        common.append("-p%s" % password)
        if fmt == "7z":
            common.append("-mhe=on")
            # Linux CLI 总以 UTF-8 存归档名且无 -mcu 开关；界面用 0 表示不分卷。
    vol_args = ["-v%s" % volume] if volume and volume not in ("0", "0b", "0k", "0m", "0g") else []

    # 旧式代码页文件名：CLI 无可靠开关，ZIP 改用 zipfile 写原始字节。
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
    # 7-Zip 对 tar/tar.gz/xz/zstd 等的 -p 静默忽略，压出来仍是明文；
    # 指定了密码就明确报错，别让用户误以为已加密。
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
    # -p 固定按 UTF-8 派生，GBK 密码只能走自研写入器（仅 ZIP）。
    if password and pwd_encoding and base_fmt != "zip":
        raise ValueError("密码编码目前仅支持 ZIP 格式（7-Zip 的密码固定按 UTF-8 处理）；"
                         "请改用 ZIP，或将「密码编码」保持为 UTF-8")
    if password and base_fmt == "zip":
        # ZIP 加密一律走自研 AES 写入器（7-Zip 的 zip+-p 报 E_INVALIDARG），
        # 自研写入器顺带解决密码编码问题。
        if volume and volume not in ("0", "0b", "0k", "0m", "0g"):
            raise ValueError("加密 ZIP 暂不支持分卷；如需分卷请使用 7z 格式")
        return _finish(zip_archive_aes(job, sources, out, password, pwd_encoding or "utf-8", level))
    if base_fmt in create_only:
        raise ValueError("7-Zip 可解压 %s，但没有开源压缩器可创建该格式；请用 7z/zip/tar.* 代替。" % fmt)
    # 7-Zip CLI 无法创建 .zst（E_NOTIMPL），改走系统 zstd 编码器。
    if base_fmt in ("zst", "zstd", "tar.zst", "tzst"):
        zstd_bin = shutil.which("zstd")
        if not zstd_bin:
            raise ValueError("当前系统没有 zstd 编码器，无法创建 %s；请改用 7z/zip/tar.gz" % fmt)
        stream_dir = tempfile.gettempdir()
        dummy = os.path.join(stream_dir, ".YuZip-stream-%s.tar" % job["id"])
        _unlink_quiet(dummy)
        try:
            p1 = subprocess.Popen([SEVENZ, "a", "-ttar", "-so", "-y", "-bb0", dummy] + sources,
                                  cwd=stream_dir, stdin=subprocess.DEVNULL,
                                  stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
            zlevel = "-%d" % max(1, min(19, level))
            # zstd 用 -T 控制线程：自动跟随或固定 N；-f 允许覆盖。
            zthreads = "-T%d" % threads if threads else "-T0"
            p2 = subprocess.Popen([zstd_bin, "-q", "-f", zlevel, zthreads, "-o", out],
                                  stdin=p1.stdout, stdout=subprocess.PIPE,
                                  stderr=subprocess.STDOUT, text=True,
                                  errors="surrogateescape", bufsize=1)
            p1.stdout.close()
            job["proc"] = p2
            job["procs"] = [p1, p2]
            try:
                all_log = _pump_pipeline(job, [p1, p2], stream=p2.stdout,
                                         log=job["log"], collect=True)
            except RuntimeError:
                _drop_partial(out, job.get("_preexisting"))
                raise
            if job.get("cancelled"):
                _drop_partial(out, job.get("_preexisting"))
                raise RuntimeError("任务已取消")
            if p2.returncode != 0 or p1.returncode != 0:
                _drop_partial(out, job.get("_preexisting"))
                raise RuntimeError("压缩失败（tar.zst 管道退出码 %d/%d）" % (p1.returncode, p2.returncode))
            return _finish({"output": out, "format": fmt, "method": "tar-zstd-pipe",
                            "volumes": count_volumes(out),
                            "outputLog": "\n".join([l for l in all_log.split("\n")
                                                    if l.strip()][-100:])})
        finally:
            # -so 下某些版本仍落下空占位符，任务结束时清掉。
            _unlink_quiet(dummy)
    if base_fmt in tar_map:
        # tar 流式送进压缩器：-so 下首个非开关参数是归档名，用不落盘的占位符
        stream_dir = tempfile.gettempdir()
        dummy = os.path.join(stream_dir, ".YuZip-stream-%s.tar" % job["id"])
        _unlink_quiet(dummy)
        try:
            p1 = subprocess.Popen([SEVENZ, "a", "-ttar", "-so", "-y", "-bb0", dummy] + sources,
                                  cwd=stream_dir,
                                  stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                  stderr=subprocess.DEVNULL)
            # -mx 属压缩器阶段，放错位置会被静默忽略。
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
            try:
                all_log = _pump_pipeline(job, [p1, p2], stream=p2.stdout,
                                         log=job["log"], collect=True)
            except RuntimeError:
                _drop_partial(out, job.get("_preexisting"))
                raise
            if job.get("cancelled"):
                _drop_partial(out, job.get("_preexisting"))
                raise RuntimeError("任务已取消")
            if p2.returncode != 0 or p1.returncode != 0:
                _drop_partial(out, job.get("_preexisting"))
                raise RuntimeError("压缩失败（tar 管道退出码 %d/%d）" % (p1.returncode, p2.returncode))
            return _finish({"output": out, "format": fmt, "method": "7zzs-tar-pipe",
                            "volumes": count_volumes(out),
                            "outputLog": "\n".join([l for l in all_log.split("\n")
                                                    if l.strip()][-100:])})
        finally:
            # 任务结束都清一次占位符，避免累积。
            try:
                os.unlink(dummy)
            except OSError:
                pass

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

# HTTP 处理器

class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        # UnixStreamServer 用字符串作为 client_address，而
        # address_string() 无法对字符串做索引。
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
        uid = self.headers.get("X-Trim-Userid", "")
        # 仅本地开发显式关闭 ACL 时补默认 uid，让纯浏览器直连（无网关注入 header）
        # 能走通 full chain；生产开关关闭时必须保留无 uid 请求被 401 拒绝的行为。
        if not uid and os.environ.get("YUZIP_DEV_NO_ACL", "") in ("1", "true", "yes", "on"):
            return "1000"
        return uid

    def do_GET(self):
        path = self._path()
        if path == "/api/ping":
            # 界面探活用，不起子进程，可频繁调用。
            json_response(self, 200, {"ok": True, "app": APP_NAME})
            return
        if path == "/api/config":
            uid = self._uid()
            if not valid_uid(uid):
                error(self, 401, "缺少有效的网关用户身份")
                return
            home = ""
            if valid_uid(uid):
                for vol in range(1, 10):
                    guess = "/vol%d/%d" % (vol, int(uid))
                    if os.path.isdir(guess):
                        home = guess
                        break
            formats = ["7z", "zip", "tar", "tar.gz", "tar.bz2", "tar.xz", "tar.zst", "gz", "bz2", "xz"]
            json_response(self, 200, {
                "ok": True, "app": APP_NAME,
                "codepages": codepage_choices(),
                "formats": formats,
                "archiveCapabilities": {f: archive_format_capabilities(f) for f in formats},
                "extractOnly": ["rar", "rar5", "arj", "lzh", "iso", "cab", "wim"],
                "home": home,
                "browseRoots": authorized_roots(uid),
            })
            return
        if path in ("/api/jobs", "/api/job", "/api/job/log"):
            uid = self._uid()
            if not valid_uid(uid):
                error(self, 401, "缺少有效的网关用户身份")
                return
        if path == "/api/jobs":
            r = {"ok": True, "jobs": list_jobs(uid)}
            r.update(job_queue_info())
            json_response(self, 200, r)
            return
        if path == "/api/job":
            q = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
            jid = q.get("id", [""])[0]
            view = job_view(jid, uid)
            if not view:
                error(self, 404, "任务不存在")
            else:
                json_response(self, 200, {"ok": True, "job": view})
            return
        if path == "/api/job/log":
# 按需取完整日志（轮询只回末尾 60 行）。
            q = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
            jid = q.get("id", [""])[0]
            with JOBS_LOCK:
                job = JOBS.get(jid)
                if job and job.get("uid") is not None and str(job["uid"]) != str(uid):
                    job = None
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
        if not valid_uid(uid):
            error(self, 401, "缺少有效的网关用户身份")
            return
        data["uid"] = int(uid)

        if path == "/api/jobs/clear":
            with JOBS_LOCK:
                for jid in [j for j, v in JOBS.items()
                            if v.get("done") and str(v.get("uid")) == str(uid)]:
                    JOBS.pop(jid, None)
            json_response(self, 200, {"ok": True})
            return

        if path == "/api/parallel":
            action = data.get("action") or "get"
            if action == "set":
                try:
                    n = set_parallel(data.get("max"))
                except ValueError as exc:
                    # 已回 400 须立刻 return，否则 n 未绑定抛错并重复写响应。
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
                if job and job.get("uid") is not None and str(job["uid"]) != str(uid):
                    job = None
                procs = list(job.get("procs") or []) if job else []
                proc = job.get("proc") if job else None
            if job:
                job["cancelled"] = True
                # 排队中直接摘除，并同步收尾状态，避免永久留在队列中无法回收。
            with PARALLEL_LOCK:
                for queued in [item for item in _JOB_QUEUE if item[0] == jid]:
                    try:
                        _JOB_QUEUE.remove(queued)
                    except ValueError:
                        pass
                if job and job.get("queued"):
                    with JOBS_LOCK:
                        job["done"] = True
                        job["finished"] = time.time()
                        job["error"] = "任务已取消"
                        job["queued"] = False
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
            # 列目录很快，直接返回结果而非任务 ID。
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
                    _unlink_quiet(tmp)
            result["ok"] = True
            json_response(self, 200, result)
            return

        if path == "/api/probe":
            try:
                result = probe_archive(data.get("path"), uid)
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
            try:
                existed = False
                if action == "list":
                    items = vault_list(uid)
                elif action == "save":
                    pwd = data.get("password")
                    # API 边界校验类型：非字符串会让 _vault_enc 原样返回而明文落盘。
                    if not isinstance(pwd, str) or not pwd:
                        error(self, 400, "密码必须是非空字符串")
                        return
                    is_new = vault_remember(uid, pwd, data.get("label"))
                    items = vault_list(uid)
                    existed = not is_new
                elif action == "update":
                    pwd = data.get("password")
                    if not isinstance(pwd, str) or not pwd:
                        error(self, 400, "密码必须是非空字符串")
                        return
                    if not vault_update(uid, data.get("id"), pwd,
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
                     "password": it.get("password")}
                    for it in items]
            json_response(self, 200, {"ok": True, "items": safe,
                                      "existed": existed})
            return

        routes = {"/api/extract": do_extract, "/api/archive": do_archive}
        fn = routes.get(path)
        if not fn:
            error(self, 404, "未知接口")
            return
        jid = new_job(path.rsplit("/", 1)[-1], data.get("title") or "", uid)
        submit_job(jid, fn, data)
        json_response(self, 202, {"ok": True, "id": jid})

class UnixServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True
    allow_reuse_address = True

# 启动时清理上次崩溃遗留的临时文件，只跑一次。
# 只扫系统临时目录的本应用前缀，避免误伤用户目录里的同名文件。
STALE_TEMP_SECONDS = 3600
_STALE_TEMP_PREFIXES = ("YuZip-split-", "YuZip-sfx-", "YuZip-tar-", ".YuZip-stream-",
                        ".YuZip-bak-", ".YuZip-over-", ".YuZip-aes-")

def sweep_stale_tempfiles():
    """删除上次异常退出遗留、且已超过 STALE_TEMP_SECONDS 的临时归档/暂存目录。"""
    import glob as _glob
    cutoff = time.time() - STALE_TEMP_SECONDS
    tmpdir = tempfile.gettempdir()
    for prefix in _STALE_TEMP_PREFIXES:
        for path in _glob.glob(os.path.join(tmpdir, prefix + "*")):
            try:
                if os.stat(path).st_mtime >= cutoff:
                    continue
                if os.path.isdir(path):
                    shutil.rmtree(path, ignore_errors=True)
                else:
                    os.unlink(path)
            except OSError:
                pass
    _sweep_journal(cutoff)

def _sweep_journal(cutoff):
    """处理日志里的用户目录临时产物（.YuZip-over-/.YuZip-aes-）。

    .YuZip-bak- 不入日志：回滚失败时备份要留给用户人工检查，不能被清扫自动删掉。
    """
    try:
        with _TEMP_JOURNAL_LOCK, open(TEMP_JOURNAL, "r", encoding="utf-8") as fh:
            lines = fh.readlines()
    except OSError:
        return
    kept = []
    changed = False
    for line in lines:
        path = line.rstrip("\n")
        if not path:
            continue
        try:
            mtime = os.stat(path).st_mtime
        except OSError:
            changed = True   # 已不存在：正常清理过但日志未及删除，丢掉该行
            continue
        if mtime >= cutoff:
            kept.append(line)
            continue
        changed = True
        if os.path.isdir(path):
            shutil.rmtree(path, ignore_errors=True)
        else:
            try:
                os.unlink(path)
            except OSError:
                pass
    if changed:
        try:
            with _TEMP_JOURNAL_LOCK, open(TEMP_JOURNAL, "w", encoding="utf-8") as fh:
                fh.writelines(kept)
        except OSError:
            pass

def _terminate_job_procs():
    """停机时终结仍在运行的 7z 子进程，避免遗留孤儿进程继续写盘。"""
    with JOBS_LOCK:
        procs = []
        for job in JOBS.values():
            procs.extend(p for p in (job.get("procs") or []) if p)
            if job.get("proc"):
                procs.append(job["proc"])
    for p in procs:
        try:
            if p.poll() is None:
                p.terminate()
        except Exception:
            pass
    for p in procs:
        try:
            p.wait(timeout=3)
        except Exception:
            try:
                p.kill()
            except Exception:
                pass

def main():
    if not os.path.isfile(SEVENZ):
        log("ERROR: 7zzs not found at %s" % SEVENZ)
        sys.exit(1)
    sweep_stale_tempfiles()
    if os.path.exists(SOCKET_PATH):
        os.unlink(SOCKET_PATH)
    os.makedirs(os.path.dirname(SOCKET_PATH), exist_ok=True)
    server = UnixServer(SOCKET_PATH, Handler)
    os.chmod(SOCKET_PATH, SOCKET_MODE)
    log("serving %s on %s (www=%s, socket mode=%o)" % (GATEWAY_PREFIX, SOCKET_PATH, WWW_DIR, SOCKET_MODE))
    # fnOS 的 stop 发 SIGTERM（cmd-main 等待 5 秒后才 SIGKILL）：转成 KeyboardInterrupt
    # 走既有的优雅退出路径，给运行中任务几秒收尾时间。
    def _on_sigterm(signum, frame):
        raise KeyboardInterrupt
    signal.signal(signal.SIGTERM, _on_sigterm)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        _terminate_job_procs()
        server.server_close()
        if os.path.exists(SOCKET_PATH):
            os.unlink(SOCKET_PATH)

if __name__ == "__main__":
    main()
