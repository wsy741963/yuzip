#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""YuZip 后端 —— 作为运行在 fnOS 统一网关之后的 Unix-socket HTTP 服务。

只使用 Python 3 标准库。压缩交由内置的
静态 7-Zip 二进制（7zzs）完成；对于文件名采用旧式（非 UTF-8）编码的 ZIP 文件，
则使用 Python 的 zipfile 进行解压/修复，以便通过选择代码页来修正乱码文件名。
通过选择代码页来修正。
"""

import collections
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
from http.server import BaseHTTPRequestHandler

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

# --- 解压/压缩任务的有限并行 ------------------------------------------------
# 同一时刻最多运行 MAX_PARALLEL 个任务；其余任务在 FIFO 队列中等待。该
# 上限可由用户配置（默认 3）并持久化，因此重启后依然有效。
DEFAULT_PARALLEL = 3
PARALLEL_MIN, PARALLEL_MAX = 1, 16
# 持久化文件放在运行数据目录（TRIM_PKGVAR 为官方注入变量）。
PARALLEL_FILE = os.environ.get("YUZIP_PARALLEL_FILE", os.path.join(
    os.environ.get("TRIM_PKGVAR") or APPDEST,
    "parallel.json"))
PARALLEL_LOCK = threading.Lock()
_JOB_QUEUE = collections.deque()   # 等待中的任务（任务号、函数、参数）
_RUNNING = 0
_ENGINE_VERSION = None   # 首次调用 /api/config 时缓存；7z 版本运行时不会变化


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
    try:
        with open(PARALLEL_FILE, "r", encoding="utf-8") as fh:
            n = int(json.load(fh).get("max"))
        return max(PARALLEL_MIN, min(PARALLEL_MAX, n))
    except Exception:
        return DEFAULT_PARALLEL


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
    return n

# ---------------------------------------------------------------------------
# 辅助函数
# ---------------------------------------------------------------------------

def log(msg):
    # 命令行中可能带有原始文件名字节（代理转义），这些字节无法编码为 UTF-8。
    # 将它们暂存到专用区，这样记录一个棘手的文件名时，
    # 就不会连带把整个请求搞崩。
    try:
        msg = "%s" % msg
    except Exception:
        pass
    print("[YuZip] %s %s" % (time.strftime("%Y-%m-%d %H:%M:%S"), json_safe(msg)), flush=True)


def json_safe(obj):
    """让响应可被编码：孤立的代理码位无法写成 UTF-8。

    目录列表中的名称可能合法地含有无法解码的文件名字节，它们以代理转义的形式传入；
    这些字节会被暂存到专用区（7-Zip 采用同样的约定），从而保持 JSON 有效，
    前端仍然可以把准确的名称回传给我们。
    前端仍然可以把准确的名称回传给我们。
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
    """当压缩包内容在没有密码时无法读取时抛出。

    携带一个标志，使前端可以将其转换为密码输入框，
    而不是显示一条普通的红色错误。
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
    # 返回解析后的路径：这才是我们实际读写的路径，因此路径校验与后续文件操作
    # 针对的都是同一个名称。
    return real


def stat_sources(paths, uid):
    """返回每个源文件的大小/类型信息，以便界面显示文件列表。"""
    out = []
    for raw in paths:
        item = {"path": raw, "size": 0, "files": 0, "dir": False, "error": ""}
        try:
            p = safe_path(raw, must_exist=True)
            item["path"] = p
            if check_acl(p, uid, "read") is False:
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


def browse_dirs(path, uid):
    """列出 /volN/... 路径下的子目录，供应用内的文件夹选择器使用。

    与 safe_path 不同，这里允许卷根目录本身（/volN）和用户主目录根目录（/volN/1000）；
    它们是合法的*浏览*起点，即使不能用作压缩源/输出文件。
    只返回当前网关用户有权读取的目录。
    只返回当前网关用户有权读取的目录。
    """
    if not path:
        # 默认起点：第一个拥有 uid 主文件夹的卷。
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
    # 返回解析后的目标路径，使调用方写入的正是被检查过的路径
    # （符号链接目录之后无法再重定向写入操作）。
    return target_real


# 7-Zip 用两种不同的方式表示它无法解码的文件名字节：
#   * 旧版本（<= 24.x）把每个字节映射到专用区的 U+EF00+byte；
#   * 当前版本（26.x）直接透传原始字节，于是 Python 的文件系统
#     解码会把它们变成代理转义（U+DC80..U+DCFF）。
# 这两种标记都是可逆的，因此列表中的名称总能还原成压缩包中存储的
# 准确字节。
PUA_BASE = 0xEF00
SUR_BASE = 0xDC00


def has_raw_bytes(name):
    """当名称携带的是无法解码的文件名字节而非文本时为 True。"""
    return any(0xEF00 <= ord(ch) <= 0xEFFF or 0xDC80 <= ord(ch) <= 0xDCFF
               for ch in name)


def pua_escape(name):
    """把带原始字节的名称暂存到专用区，使其能在 JSON 中存活。

    孤立的代理码位无法编码成 UTF-8，而所有响应都是 JSON，因此在输出时把带原始字节的名称
    统一规范化为 U+EF00+byte。

    转换的是整个名称，而不只是其中的代理字符。在某个旧式编码的名称内部，一对字节有可能本身恰好
    是合法的 UTF-8（例如 GBK 字节 C4 BC 同时也是 U+013C），此时该字符会被正常解码；如果只重写代理字符，
    按字节还原时就会把它丢掉。
    按字节还原时就会把它丢掉。
    """
    if not any(0xDC80 <= ord(ch) <= 0xDCFF for ch in name):
        return name
    # ASCII 保持可读（路径保留其分隔符），其余每个字节都转换为 U+EF00+byte。
    # 两种形式都能 1:1 转回。
    return "".join(chr(b) if b < 0x80 else chr(PUA_BASE + b)
                   for b in name_to_bytes(name))


def name_to_bytes(name):
    """把 7-Zip 列表中的名称还原为压缩包里存储的原始字节。"""
    if any(0xEF00 <= ord(ch) <= 0xEFFF for ch in name):
        # 占位符形式：每个字节对应一个字符。专用区之外的字符都是纯 ASCII（见 pua_escape），
        # 因此可以直接映射回去。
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
    """用选定的旧式代码页重新解码压缩包成员名称。

    `from_bytes` 用于 7-Zip 列出的任何内容：其中无法解码的字节以专用区字符或代理转义的形式传入，
    而不是 CP437 文本。普通 ZIP 成员仍需要 CP437 往返转换。
    文本。普通 ZIP 成员仍需要 CP437 往返转换。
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
    """当列表中的名称不是纯文本（即字节并非 UTF-8）时为 True。"""
    return has_raw_bytes(name) or any(0x2500 <= ord(ch) <= 0x259F for ch in name) or bool(
        re.search(r"[ÃÂÐÑÒÓÔÕÖØÙÚÛÜÝÞß][\x80-\xff]", name)
    )


CODEPAGES = ("gbk", "big5", "cp932", "cp949", "cp850", "cp437")


def score_decoded(text):
    """一个解码后的名称有多像真正的文件名文本。

    单字节代码页在技术上几乎可以解码任意字节序列，因此“能解码”本身并不是证据。通过统计 CJK 汉字数量，
    并对错误猜测产生的副产物（半角片假名、C1 控制字符、未知 CJK 区段）扣分，可以可靠地区分同一串字节
    究竟是 GBK 还是 CP932。
    未知 CJK 区段）扣分，可以可靠地区分同一串字节究竟是 GBK 还是 CP932。
    """
    score = 0
    for ch in text:
        cp = ord(ch)
        if cp < 0x20 or 0x7F <= cp <= 0x9F:
            score -= 5
        elif 0xFF61 <= cp <= 0xFF9F:
            # 半角片假名：CP932 强行吞下本不该由它解码的 GBK 字节时产生的结果。
            # 的结果。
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


# 本应用发布于 fnOS 大陆版，几乎每个旧式压缩包都来自中文 Windows 机器。
# 因此得分相同时优先选择 GBK/Big5，而不是那些仅仅把同样字节解码成更罕见字符的代码页。
# 而是那些仅仅把同样字节解码成更罕见字符的代码页。
CODEPAGE_PRIOR = {"gbk": 2, "big5": 1}


def pick_codepage(names):
    """选择最能解释这些带原始字节名称的旧式代码页。"""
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
    """为含有无法解码名称的列表挑选旧式代码页。"""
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
    """为当前网关用户调用 trim.file.checkUserACL。

    返回 True（允许）、False（拒绝）或 None（无法检查 —— 本地开发环境）。
    """
    token = os.environ.get("TRIM_API_TOKEN", "")
    if not token:
        # 完全没有 token 说明我们不在 fnOS 网关之后运行（本地开发）。
        # 没有可校验的对象，因此直接放行。
        return None
    if not uid:
        # 在 fnOS 内部，网关总会注入用户 ID；缺失 ID 说明请求并非经由网关而来，
        # 因此拒绝。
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
        # 存在 token 时必须“失败即关闭”：无法连通的 ACL 服务绝不能变成“所有人可读写所有文件”。
        # 译成：绝不因 ACL 服务不可达而放行一切。
        log("ACL check failed (%s), denying" % exc)
        return False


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


# ---------------------------------------------------------------------------
# 密码库
# ---------------------------------------------------------------------------
# 保存解压密码，这样再次打开同一个压缩包时就不必重新输入。按网关用户分别存储，权限 0600，
# 绝不以明文形式回传给浏览器。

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
    """逐个尝试已保存的密码，直到某个密码能列出该压缩包。

    返回可用的密码或 "" —— 这正是“已配置的密码可直接选用”而不再询问用户的原因。
    """
    if not path:
        return ""
    items = vault_list(uid)
    if not items:
        return ""
    # 与这个确切路径绑定的条目优先，其余次之。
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
    # -y 必须紧跟在命令之后：如果调用方使用 `--` 停止开关解析，末尾的 -y 会被当作文件名解析。
    # 解析。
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
        # 在捕获的输出中保留空行：`l -slt` 用空行作为成员块之间的分隔符，
        # 丢掉它们会把所有条目合并在一起。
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
    """创建一个成员名称为旧式代码页原始字节的 ZIP。

    直接写入本地文件头和中央目录头，使名称字节保持 GBK/Big5/... 且第 11 位（UTF-8 标志）保持清零，
    这正是 Windows 资源管理器与旧工具所期望的。数据通过 zlib deflate 流式处理（不整体缓冲文件），
    随后原地修补头部中的大小字段，因此生成结果是一个普通的可移植 ZIP。
    数据通过 zlib deflate 流式处理（不整体缓冲文件），
    随后原地修补头部中的大小字段，因此生成结果是一个普通的可移植 ZIP。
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
                # 目录记录用于保留空文件夹；ZIP 的使用方通过结尾的斜杠来识别它们。
                # 文件夹。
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
    # 传统 ZIP 尾部用 32 位保存大小/偏移，用 16 位保存条目数量。此处不写入 ZIP64 记录，
    # 因此拒绝越界情况，而不是生成损坏的压缩包。
    # 因此拒绝越界情况，而不是生成损坏的压缩包。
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
            # 将 crc/csize/usize 修补进本地文件头（偏移 14/18/22）
            fh.seek(offset + 14)
            fh.write(struct.pack("<3L", crc, csize, usize))
            fh.seek(end)
            central.append((name, crc, csize, usize, offset, dtime, ddate, False))
            job["progress"] = int((i + 1) * 100 / total)
            job["log"].append(arc)
            del job["log"][:-300]

        cd_start = fh.tell()
        for name, crc, csize, usize, offset, dtime, ddate, is_dir in central:
            # 目录以存储方式保存（method 0）；文件在上面已用 deflate 压缩。
            method = 0 if is_dir else 8
            # “创建者”设为 UNIX (3)，使 external_attr 携带真实的 mode 位：
            # 这样 Linux 下的使用方才能看到可执行位和文件夹。
            made_by = (3 << 8) | 20
            ext_attr = ((0o40755 if is_dir else 0o100644) & 0xFFFF) << 16
            fh.write(struct.pack("<4s6H3L5H2L", b"PK\x01\x02", made_by, 20, 0, method,
                                 dtime, ddate, crc, csize, usize, len(name), 0, 0, 0, 0,
                                 ext_attr, offset) + name)
        cd_size = fh.tell() - cd_start
        fh.write(struct.pack("<4s4H2LH", b"PK\x05\x06", 0, 0, len(central), len(central),
                             cd_size, cd_start, 0))


def _head_bytes(path, n=512):
    try:
        with open(path, "rb") as f:
            return f.read(n)
    except Exception:
        return b""


def is_gzip_tar(path):
    """当 gzip/bzip2/xz 流解压后是 tar 归档时为 True。

    用于没有扩展名（裸）的文件 —— 这类文件的真实格式必须从字节而非名称嗅探。只解压前 512 字节。
    """
    # 必须读到 6 字节：bzip2 的魔数是 3 字节、xz 是 6 字节，
    # 只读 2 字节会让这两个分支的判断永远不成立。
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
    """忽略扩展名，根据魔数检测真实的压缩包格式。

    返回规范化标签（7z / zip / rar / rar5 / tar / tar.gz / tar.bz2 / tar.xz / gzip / bzip2 / xz / zstd / iso / cab / ...），
    未知时返回 ""。这使我们能打开没有后缀的裸文件，并告诉用户名称错误的文件到底是什么。
    返回规范化标签（7z / zip / rar / rar5 / tar / tar.gz / tar.bz2 / tar.xz / gzip / bzip2 / xz / zstd / iso / cab / ...），
    未知时返回 ""。这使我们能打开没有后缀的裸文件，并告诉用户名称错误的文件到底是什么。
    """
    head = _head_bytes(path, 512)
    if not head:
        return ""
    # ZIP 即使拼接在很长的前缀之后仍然是 ZIP（见 zip_prefix_offset）。
    if zip_prefix_offset(path) >= 0:
        return "zip"
    if head.startswith(b"7z\xbc\xaf\x27\x1c"):
        return "7z"
    if head.startswith(b"Rar!\x1a\x07\x01\x00"):
        return "rar5"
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
    """当 path 是单流 *.tar.* 文件时，返回其内部压缩器的名称。

    7-Zip 把 foo.tar.gz 当作一个包含名为 foo.tar 的成员的 gzip 归档处理，
    因此列出时只有一个条目，而 `x -- member` 无法过滤任何内容。这类文件必须展开两次：
    先 gzip 输入 -> 再进行 tar 的列出/解压。通过魔数检测，对裸（无扩展名）流同样有效。
    先 gzip 输入 -> 再进行 tar 的列出/解压。通过魔数检测，对裸（无扩展名）流同样有效。
    """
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
    """将 `7zz l -slt` 的输出解析为成员条目。

    列表以头信息块（归档路径、Type、Physical Size）开头，后面跟着一个 "----------" 分隔行；
    只有该分隔行之后的块才是成员，块之间用空行而非破折号分隔。
    只有该分隔行之后的块才是成员，块之间用空行而非破折号分隔。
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
    # 根据 7-Zip 的属性字符串（"D" 标志）标记目录。压缩包中是否存在文件夹取决于归档本身；
    # 如果存在，则把文件夹排在最前，并为其赋予其下所有内容的总大小。
    # 如果存在，则把文件夹排在最前，并为其赋予其下所有内容的总大小。
    for e in entries:
        attrs = e.get("Attributes", "") or ""
        e["Folder"] = bool(e.get("Folder") or attrs.lstrip().startswith("D") or
                           " D " in (" " + attrs + " "))
    folders = [e for e in entries if e["Folder"]]
    if folders:
        # 先为文件路径建立一次索引，再用二分查找回答每个文件夹的“前缀下总和”，
        # 而不是重新扫描每个条目（当压缩包包含很多文件夹时那是 O(n²)）。
        # 而不是重新扫描每个条目（当压缩包包含很多文件夹时那是 O(n²)）。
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
            # 上界：任何以 `prefix` 开头的字符串都排在 `prefix` + U+10FFFF（最高 Unicode 码位）之前。
            # 之前。
            hi = bisect.bisect_right(paths, prefix + "\U0010ffff")
            under = cumulative[hi] - cumulative[lo]
            own = int(float(e.get("Size", 0) or 0))
            e["Size"] = max(own, under)
        entries.sort(key=lambda x: (not x["Folder"], x["Path"].lower()))
    return entries


# ---------------------------------------------------------------------------
# 任务管理
# ---------------------------------------------------------------------------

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
            "progress": 0, "log": [], "error": None, "result": None,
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
            "log": job["log"][-60:], "error": job["error"], "result": job["result"],
            "cancelled": job.get("cancelled", False),
            "queued": job.get("queued", False),
            "started": job.get("started", 0),
            "elapsed": round((job.get("finished") or time.time()) - job.get("started", 0), 1),
            # 当压缩包需要密码时设置：界面随后弹出输入框，
            # 而不是显示一条光秃秃的错误。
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
    # 排队期间已被取消：不再启动任何子进程，直接标记完成。
    # 这覆盖了“任务已从队列取出但尚未真正开始”的竞态窗口。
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
        # 清理为此任务创建的临时 ZIP 切片。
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


# ---------------------------------------------------------------------------
# 操作
# ---------------------------------------------------------------------------

def zip_prefix_offset(path):
    """在可能带前缀的文件中，ZIP 归档开始的字节偏移。

    普通 ZIP 返回 0；自解压/拼接式 ZIP（MP4 头、EXE 存根等）返回正的偏移量；
    文件不是有效 ZIP 时返回 -1。Python 的 zipfile 能容忍这类前缀；7-Zip 只对较短的前缀容忍，
    因此知道偏移量后，我们可以给它一个干净的切片。
    因此知道偏移量后，我们可以给它一个干净的切片。
    """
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


def sfx_zip_path(path, job):
    """把带前缀归档中的 ZIP 部分提取到临时文件。

    临时文件登记在任务上，任务结束时删除。否则，对于拼接在很大前缀（例如 44 MB MP4）之后的 ZIP，
    即使 ZIP 本身完全有效，7-Zip 也会报告 "Is not archive"。
    即使 ZIP 本身完全有效，7-Zip 也会报告 "Is not archive"。
    """
    prefix = zip_prefix_offset(path)
    if prefix <= 0:
        return path
    fd, tmp = tempfile.mkstemp(prefix="YuZip-sfx-", suffix=".zip")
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
        log("prefixed ZIP: stripped %d bytes into %s" % (prefix, tmp))
        return tmp
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def detect_mislabeled(path):
    """当文件的扩展名与其真实格式不符时，返回一条有用的提示信息。

    一个很常见的支持场景是：把视频/媒体文件改名为 .zip（或 .7z）。7-Zip 只会报笼统的 "Is not archive"；
    这里嗅探真实的魔数，让界面告诉用户这个文件到底是什么。带有非 ZIP 前缀的*有效* ZIP
    （自解压/拼接式归档）不属于格式不符：它们确实可以打开，由 sfx_zip_path() 处理。
    处理。
    （自解压/拼接式归档）不属于格式不符：它们确实可以打开，由 sfx_zip_path() 处理。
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
    # 真正的 ZIP（无论是否带前缀）永远不算格式不符，无论其扩展名或开头字节如何。
    # 如何。
    if zip_prefix_offset(path) >= 0:
        return ""
    # 偏移 4 处的 ftyp = ISO BMFF（MP4/M4V/MOV/HEIC）。不是归档。
    if len(head) >= 12 and head[4:8] == b"ftyp":
        brand = head[8:12].decode("ascii", "replace").strip()
        label = {"isom": "MP4 视频", "mp41": "MP4 视频", "mp42": "MP4 视频",
                 "qt  ": "MOV 视频", "heic": "HEIC 图片"}.get(brand, "视频/媒体文件")
        return "这个文件其实是 %s（扩展名是 .%s，但内容是 %s 格式），不是压缩包，无法解压。" % (
            label, ext, brand or "MP4")
    # 其他明显、确定不是归档的魔数。
    magic_labels = [
        (b"\x89PNG\r\n\x1a\n", "PNG 图片"),
        (b"\xff\xd8\xff", "JPEG 图片"),
        (b"%PDF", "PDF 文档"),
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
        # 尚未输入密码：复用用户已为这个压缩包保存的密码，而不是再次询问。
        # 码。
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
        zpath = sfx_zip_path(path, job)
        if zpath != path:
            largs.insert(1, "-tzip")  # 在剥离后的副本上强制指定 ZIP 类型
        largs += ["--", zpath]
        rc, out = run7z(largs, job=job)
    lowered = (out or "").lower()
    if "enter password" in lowered or "wrong password" in lowered:
        if auto_unlocked:
            # 已保存的密码不再适用：转入询问用户。
            raise PasswordRequired("保存的密码打不开这个压缩包，请输入密码")
        raise PasswordRequired("该压缩包已加密（含文件名），需要密码才能列出内容")
    parsed = parse_7z_listing(out)
    if rc != 0 and not parsed:
        raise RuntimeError("7-Zip 无法读取压缩包（可能需要密码或分卷不完整）")
    entries = parsed
    # 7-Zip 无法解码的名称（7z/rar/tar 和 ZIP 一样存放原始的非 UTF-8 字节）通过所选代码页以文本形式回传。
    # 文本形式回传。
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
        # 告知前端使用了密码库中的密码，以便显示提示并在下拉框中提供该值。
        # 该值。
        "autoUnlocked": auto_unlocked,
        "usedPassword": lpassword if auto_unlocked else "",
    }


def extract_zip_with_codec(job, path, dest, codec, members=None, overwrite=True):
    """用 Python 解压旧式编码的 ZIP，并修复成员名称。"""
    os.makedirs(dest, exist_ok=True)
    wanted = None
    if members:
        # 界面可能发送原始 7-Zip 名称（专用区字符）或修复后的名称；两者都接受，
        # 这样在切换代码页之前所做的选择仍然能够匹配。
        # 匹配。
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
    """当 ZIP 的名称无法按 UTF-8 解码时为 True。

    7-Zip 会把这类名称输出成乱码，提前检测出来就能走修复路径，
    而不是留下一个名称全坏的文件夹。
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
            del job["log"][:-300]
    p2.wait()
    p1.wait()
    job["proc"] = None
    if job.get("cancelled"):
        raise RuntimeError("任务已取消")
    return "\n".join(lines)


def extract_tar_stream(job, path, dest, members, overwrite, threads, password, codec="", existing=None):
    """通过将外层流管道输入 tar 来解压 foo.tar.gz/.tar.xz/...。

    7-Zip 无法对从 stdin 读取的流应用成员过滤，因此当指定了成员时，
    先把 tar 展开到临时目录，再把选中的路径移动到目标位置。
    先把 tar 展开到临时目录，再把选中的路径移动到目标位置。
    """
    if password:
        raise ValueError("%s 不支持按成员解压，请先解压外层流或改用 7z/zip" % os.path.basename(path))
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
        # 磁盘上暂存的名称是原始字节；用同样的方式规范化所选名称，
        # 使修复后的“中文.txt”仍然能匹配刚写入的文件。
        wanted = set()
        for m in members:
            normalized = m.replace("\\", "/")
            # 只去掉开头的一个 "./"，而不是去掉所有开头的 . 或 / ——
            # `.lstrip("./")` 会把名为 `.hidden` 的成员变成 `hidden`。
            if normalized.startswith("./"):
                normalized = normalized[2:]
            normalized = normalized.lstrip("/")
            wanted.add(normalized)
            pua = pua_escape(m).replace("\\", "/")
            if pua.startswith("./"):
                pua = pua[2:]
            wanted.add(pua.lstrip("/"))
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
    renamed, used = repair_extracted_names(dest, codec, existing)
    result = {"dest": dest, "method": "7zzs-tar-stream", "output": out[-4000:]}
    if renamed:
        result["renamed"] = renamed
        result["filenameEncoding"] = used
        result["note"] = "文件名非 UTF-8，已按 %s 还原 %d 个名称" % (used.upper(), renamed)
    return result


def _snapshot_paths(root):
    """记录目录树里所有已存在的绝对路径（字节形式），用于区分本次解压的新文件。"""
    seen = set()
    for dirpath, dirnames, filenames in os.walk(root.encode()):
        for name in dirnames + filenames:
            seen.add(os.path.join(dirpath, name))
    return seen


def _raw_name_entries(root, exclude=None):
    """为旧式名称生成 (dirpath_bytes, disk_name_bytes, raw_name_bytes)。

    根据版本不同，7-Zip 把无法解码的成员名称写入磁盘的方式有两种：
    * 26.x 直接透传字节，因此名称根本不是合法的 UTF-8；
    * 较旧的版本把每个字节暂存到 U+EF00..U+EFFF，这*是*合法的 UTF-8。
    两种形式都需要：`disk_name` 是磁盘上实际存在的名称（用作重命名来源），
    而 `raw_name` 是恢复出的原始字节（用于解码）。
    `exclude` 是解压前就存在的路径集合，命中时跳过，避免误改目标目录里无关的旧文件。
    """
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
    """把 7-Zip 以原始非 UTF-8 字节写入的文件/目录重命名为真实文本。

    解压旧式编码的 7z/rar/tar 会把归档中的原始字节留在磁盘上，所有文件管理器都显示成乱码。
    这些字节是某个旧式代码页中的原始名称，解码后重命名，就能让结果看起来
    就像归档一直是 UTF-8 的一样。
    `existing` 是解压前已存在的路径集合，只处理本次解压新产生的乱码文件。
    """
    found = list(_raw_name_entries(dest, existing))
    if not found:
        return 0, ""

    if not codec or codec.lower() in ("utf-8", "utf8", "auto"):
        # 根据磁盘上实际存在的名称对候选代码页评分。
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
    """把选中的成员名称转换为 7-Zip 真正能匹配的 argv 条目。

    界面显示的名称可能是修复后的文本（“中文.txt”）或专用区占位符，而归档中存储的是原始非 UTF-8 字节。
    匹配只能按字节进行，因此把每个候选名称还原为归档中存储的字节，并作为字节传给 7-Zip。
    字节。
    匹配只能按字节进行，因此把每个候选名称还原为归档中存储的字节，并作为字节传给 7-Zip。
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
    # 对于拼接在很长前缀之后的 ZIP，7-Zip 无法自动识别出归档。
    # 改为对 ZIP 部分的干净副本进行操作。
    zpath = sfx_zip_path(path, job)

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
    # 先记录目标目录原有的文件，解压后的乱码修复只处理本次新增的文件，
    # 避免把用户目录中本来就存在的非 UTF-8 名称一并改名。
    existing_before = _snapshot_paths(dest) if os.path.isdir(dest) else set()
    os.makedirs(dest, exist_ok=True)

    # 旧式代码页修复路径：仅限 ZIP，且无密码（zipfile 无法解密）。
    auto_cp = False
    if not codec and not password and zip_needs_codepage(zpath, password):
        # 没有选择代码页，但 7-Zip 会产生乱码名称：猜测 GBK —— 这是中文 ZIP 中绝大多数情况，
        # 并明确告知用户。
        codec, auto_cp = "gbk", True
    if codec and is_zip(path) and not password and codec.lower() not in ("utf-8", "utf8", "auto"):
        count, skipped = extract_zip_with_codec(job, zpath, dest, codec, members, overwrite)
        result = {"dest": dest, "files": count, "skipped": skipped, "method": "zipfile-codepage",
                  "filenameEncoding": codec}
        if auto_cp:
            result["note"] = "文件名非 UTF-8，已自动按 GBK 还原；若不是中文乱码，请手动选择正确编码后重试"
        return result

    wrapper = tar_wrapper(path)
    if wrapper:
        return extract_tar_stream(job, path, dest, members, overwrite, threads, password, codec,
                                  existing_before)

    args = ["x", "-mmt=%d" % threads if threads else "-mmt=on", "-o%s" % dest]
    if password:
        args.append("-p%s" % password)
    if not overwrite:
        args.append("-aos")  # 跳过磁盘上已存在的文件
    if zpath != path:
        args.insert(1, "-tzip")  # 在剥离后的副本上强制指定 ZIP 类型
    # 只用一个 "--"：其后的所有内容都是文件名，且第一个文件名必须是归档本身，
    # 成员过滤器跟在它后面。
    args += ["--", zpath]
    if members:
        args += member_filters(members, codec)
    rc, out = run7z(args, job=job)
    if rc != 0:
        lowered = (out or "").lower()
        if "wrong password" in lowered or "enter password" in lowered or "data error" in lowered:
            raise PasswordRequired("密码错误或压缩包已损坏，请检查密码后重试")
        raise RuntimeError("解压失败（退出码 %d）。若因文件名乱码，请在列表中切换编码后重试；若因加密请填写密码。" % rc)
    # 被 7-Zip 静默忽略的选择几乎总是名称不匹配：界面发送的是修复后的文本，
    # 而归档中存储的是原始字节。只有当选择是非 ASCII（编码问题）
    # 且没有 -aos 可能跳过的预先存在文件时，才将其视为错误。
    if members and overwrite:
        zero = re.search(r"Files:\s*0\b", out or "") or "No files to process" in (out or "")
        suspect = any(has_raw_bytes(m) or any(ord(ch) > 127 for ch in str(m)) for m in members)
        if zero and suspect:
            raise RuntimeError(
                "没有匹配到选中的文件（文件名编码可能不对）。请在「文件名编码」里选择正确的编码后重新打开，再勾选解压。")
    renamed, used = repair_extracted_names(dest, codec, existing_before)
    result = {"dest": dest, "method": "7zzs", "output": out[-4000:]}
    if renamed:
        result["renamed"] = renamed
        result["filenameEncoding"] = used
        result["note"] = "文件名非 UTF-8，已按 %s 还原 %d 个名称" % (used.upper(), renamed)
    return result


def _drop_partial(out, created=None):
    """删除本任务创建的写了一半的归档以及所有分卷。

    ``created`` 是运行前就已存在的匹配文件名集合；它们属于用户，绝不能删除。
    省略该参数时，为了兼容直接调用方，视为“之前没有任何文件存在”；但 do_archive 始终传入快照。
    """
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
    # 7-Zip 的 Linux CLI（7zz/7zzs）总是把归档名称以 UTF-8 存储，并且没有 -mcu 开关；
    # 传入该开关会让 7zz 25+/26+ 以 E_INVALIDARG 失败
    # （"One or more arguments are invalid"）。因此界面原来的 `utf8: true` 默认值破坏了一切归档。
    # UTF-8 已是默认行为，无需任何操作。
    # 旧式代码页在下面通过 Python 写入器单独处理。
    # 界面用 "0" 表示“不分卷”；-v0 不是合法的分卷大小。
    vol_args = ["-v%s" % volume] if volume and volume not in ("0", "0b", "0k", "0m", "0g") else []

    # GBK/Big5/Shift-JIS 文件名支持。7-Zip 的 Linux CLI 没有可靠的旧式代码页开关来处理归档名称，
    # 因此对 ZIP 我们使用 Python 的 zipfile 自行写入编码后的原始字节（不设置 mcu 标志）。
    # 标志）。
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
    if wanted_cp and wanted_cp not in ("auto", "gbk", "big5", "cp936", "cp950", "cp932", "cp949", "cp437", "cp850", "shift-jis", "shift_jis", "euc-kr"):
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
                del job["log"][:-300]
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
        return {"output": out, "format": fmt, "method": "tar-zstd-pipe",
                "volumes": count_volumes(out), "outputLog": "\n".join(lines[-100:])}
    if base_fmt in tar_map:
        # 把 tar 流式送入选定的压缩器，以生成标准的 .tar.gz 等文件。
        # 使用 -so 时，第一个非开关参数是归档名称，而不是源文件。
        # 若没有占位符，7-Zip 会把 sources[0] 当作归档名称，并静默地把当前目录归档。
        # 由于所有内容都输出到 stdout，这个占位符永远不会被写入。
        # 写入。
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
        # 压缩级别属于压缩器阶段，而不是 tar 容器，
        # 否则 `-mx` 对 .tar.gz/.bz2/.xz 会被静默忽略。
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
                del job["log"][:-300]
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
        return {"output": out, "format": fmt, "method": "7zzs-tar-pipe",
                "volumes": count_volumes(out),
                "outputLog": "\n".join(lines[-100:])}

    # 7-Zip 直接处理的普通格式：7z、zip、tar、gz、bz2、xz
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
    return {"output": out, "format": fmt, "method": "7zzs",
            "volumes": count_volumes(out), "outputLog": out_log[-4000:]}


# ---------------------------------------------------------------------------
# HTTP 处理器
# ---------------------------------------------------------------------------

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
            # 界面周期性状态检查用的轻量级存活探针 ——
            # 不启动子进程，可以安全地每隔几秒调用一次。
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
            json_response(self, 200, {
                "ok": True, "app": APP_NAME, "engine": ver,
                "codepages": codepage_choices(),
                "formats": ["7z", "zip", "tar", "tar.gz", "tar.bz2", "tar.xz", "tar.zst", "gz", "bz2", "xz"],
                "extractOnly": ["rar", "rar5", "arj", "lzh", "iso", "cab", "wim"],
                "home": home,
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
            # 按需拉取完整日志：列表轮询只回传末尾 60 行以保持轻量，
            # 用户点“复制输出”时才从这里取得全部（最多 300 行）。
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
        # 静态文件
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
            # 若任务还在排队，直接把它从队列中摘除，避免轮到它时才被跳过、
            # 期间一直显示“排队中”。摘除后不再占用并发槽位。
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
            # 列目录很快，而且界面会就地渲染它，因此直接返回结果，
            # 而不是给调用方一个还需要轮询的任务 ID。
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
                # /api/list 不经过 worker()，因此在这里清理所有临时 SFX ZIP 切片，
                # 否则它们会泄漏到 /tmp。
                for tmp in job.pop("tempfiles", []):
                    try:
                        os.unlink(tmp)
                    except OSError:
                        pass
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
            # 网关环境下只认网关注入的用户身份，绝不信任请求体里伪造的 uid；
            # 本地开发没有网关头时才退回请求体（仅调试用）。
            gateway_uid = self._uid()
            uid = gateway_uid if gateway_uid else data.get("uid")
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
