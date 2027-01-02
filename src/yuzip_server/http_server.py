# —— 职责：HTTP 服务：路由、UnixServer、启动清理与 main ——

import base64
import collections
import contextlib
import glob
import gzip
import hashlib
import json
import fcntl
import functools
import os
import re
import shutil
import signal
import socketserver
import stat
import sys
import tempfile
import threading
import time
import urllib.parse
import uuid
from http.server import BaseHTTPRequestHandler
from . import config as _yz_config, downloads

# stat 仅用于服务端复用已读文件。浏览器的地址与 ETag 由内容决定，重新打包不影响命中。
# 用有上限的 LRU，避免静态文件路径极多时缓存无限增长（其它缓存均有上限，此处补上）。
_STATIC_CACHE = collections.OrderedDict()
_STATIC_CACHE_MAX = 128
_STATIC_CACHE_LOCK = threading.Lock()
# 同步重接口信号量由 core.HEAVY_SYNC 统一持有，导入后注入 _HEAVY_API。
# 线程数上限：超过后新连接立即关闭，避免大量慢连接把进程拖进线程风暴。
_REQUEST_SLOTS = threading.BoundedSemaphore(64)

_prechecks = {}
_precheck_lock = threading.Lock()

# 创建任务接口的提交幂等缓存：仅内存保存结果快照，键为 (uid, clientRequestId)。
_CREATE_IDEMPOTENT_PATHS = frozenset({"/api/extract", "/api/archive", "/api/test", "/api/batch-extract"})
_CLIENT_REQUEST_ID_RE = re.compile(r"[A-Za-z0-9_-]{8,80}")
_SUBMIT_IDEM_TTL = 600.0
_SUBMIT_IDEM_MAX = 512
_SUBMIT_IDEM_WAIT = 20.0
_submit_idem = collections.OrderedDict()
_submit_idem_lock = threading.Lock()


class _TeeWFile:
    def __init__(self, raw, buf):
        self._raw = raw
        self._buf = buf

    def write(self, data):
        self._buf.extend(data)
        return self._raw.write(data)

    def __getattr__(self, name):
        return getattr(self._raw, name)


class _ResponseCapture:
    """透传响应到底层 handler，同时记录状态码与响应体供幂等缓存复用。"""
    def __init__(self, real):
        self._real = real
        self.code = None
        self.body_buf = bytearray()
        self.wfile = _TeeWFile(real.wfile, self.body_buf)

    def send_response(self, code, *args, **kwargs):
        self.code = code
        return self._real.send_response(code, *args, **kwargs)

    def __getattr__(self, name):
        return getattr(self._real, name)

    @property
    def _yz_responded(self):
        return self._real._yz_responded

    @_yz_responded.setter
    def _yz_responded(self, value):
        self._real._yz_responded = value


def _prune_submit_idem_locked(now):
    for k in list(_submit_idem.keys()):
        if now - _submit_idem[k]["ts"] > _SUBMIT_IDEM_TTL:
            _submit_idem.pop(k, None)


def _dispatch_create_post(handler, path, data, uid, dispatch):
    """仅对创建任务接口按 clientRequestId 幂等；未提供该字段时兼容旧客户端直接透传。"""
    if path not in _CREATE_IDEMPOTENT_PATHS or "clientRequestId" not in data:
        return dispatch(handler, path, data, uid)
    cid = data.get("clientRequestId")
    if not isinstance(cid, str) or not _CLIENT_REQUEST_ID_RE.fullmatch(cid):
        _yz_http_helpers.error(handler, 400, "clientRequestId 格式无效（需 8-80 位字母、数字、下划线或连字符）")
        return
    clean_data = {k: v for k, v in data.items() if k != "clientRequestId"}
    try:
        canonical = json.dumps(clean_data, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    except (TypeError, ValueError):
        _yz_http_helpers.error(handler, 400, "请求参数无法序列化")
        return
    # 指纹只在内存计算与保存，不落盘、不写日志（包含密码的 payload 不外泄原文）。
    fp = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    key = (str(uid), cid)
    now = time.time()
    entry = None
    action, cached_code, cached_body = "run", None, None
    with _submit_idem_lock:
        _prune_submit_idem_locked(now)
        entry = _submit_idem.get(key)
        if entry is None:
            while len(_submit_idem) >= _SUBMIT_IDEM_MAX:
                done_key = next((k for k, v in _submit_idem.items() if v["done"]), next(iter(_submit_idem)))
                _submit_idem.pop(done_key, None)
            entry = {"fp": fp, "done": False, "event": threading.Event(), "code": None, "body": None, "ts": now}
            _submit_idem[key] = entry
        elif entry["fp"] != fp:
            action = "conflict"
        elif entry["done"]:
            action, cached_code, cached_body = "replay", entry["code"], dict(entry["body"])
        else:
            action = "wait"

    if action == "conflict":
        _yz_http_helpers.error(handler, 409, "相同 clientRequestId 对应不同的请求内容")
        return
    if action == "replay":
        _yz_http_helpers.json_response(handler, cached_code, cached_body)
        return
    if action == "wait":
        if not entry["event"].wait(_SUBMIT_IDEM_WAIT):
            _yz_http_helpers.error(handler, 503, "相同请求仍在处理中，请稍后到任务页确认")
            return
        with _submit_idem_lock:
            cur = _submit_idem.get(key)
            body = dict(cur["body"]) if cur is not None and cur.get("done") else None
            code = cur["code"] if body is not None else None
        if body is not None:
            _yz_http_helpers.json_response(handler, code, body)
        else:
            _yz_http_helpers.error(handler, 409, "相同请求未完成创建，请确认后重试")
        return

    cap = _ResponseCapture(handler)
    try:
        result = dispatch(cap, path, clean_data, uid)
    except BaseException:
        with _submit_idem_lock:
            if _submit_idem.get(key) is entry:
                _submit_idem.pop(key, None)
            entry["event"].set()
        raise
    body_obj = None
    if cap.code is not None and 200 <= cap.code < 300:
        try:
            body_obj = json.loads(bytes(cap.body_buf).decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            body_obj = None
    with _submit_idem_lock:
        if isinstance(body_obj, dict) and body_obj.get("ok") is True:
            entry["done"] = True
            entry["code"] = cap.code
            entry["body"] = dict(body_obj)
        else:
            if _submit_idem.get(key) is entry:
                _submit_idem.pop(key, None)
        entry["event"].set()
    return result

# 单账号同时进入同步预检/列表/probe 的请求数上限，防止单用户占满全局 HEAVY_SYNC 槽位。
_SYNC_UID_MAX = 4
_sync_uid_counts = collections.Counter()
_sync_uid_lock = threading.Lock()


def _local_admin_uids():
    uids = {"0"}
    for name in ("YUZIP_PARALLEL_ADMINS", "YUZIP_ADMIN_UIDS"):
        for item in re.split(r"[,\s]+", os.environ.get(name, "").strip()):
            if item.isdigit() and len(item) <= 20:
                uids.add(str(int(item)))
    return uids


def _request_is_admin(handler):
    """管理员判定默认认网关 X-Trim-Isadmin；信任边界在网关剥头重注入与 0600 socket。
    本地收紧可设 YUZIP_TRUST_ISADMIN_HEADER=0 关闭网关头信任，只认本地白名单或 uid 0；
    YUZIP_PARALLEL_ADMINS/YUZIP_ADMIN_UIDS 白名单内 uid 在两种模式下均被认可。"""
    trust_env = os.environ.get("YUZIP_TRUST_ISADMIN_HEADER")
    # socket 非仅属主可访问时，默认不信任网关管理员头，须显式开启。
    trust = (trust_env == "1") if _yz_config.SOCKET_MODE & 0o077 else (trust_env != "0")
    if trust and handler.headers.get("X-Trim-Isadmin", "").lower() == "true":
        return True
    uid = handler.headers.get("X-Trim-Userid", "")
    return bool(_yz_core.valid_uid(uid) and str(int(uid)) in _local_admin_uids())


def _can_set_parallel(uid, admin=False):
    # 网关提供的 UID 与管理员头为准，不采信客户端提交的管理员标记。
    return (_yz_acl._dev_no_acl() or bool(admin) or str(uid) == "0" or
            str(uid) in _local_admin_uids())


def _static_file(target):
    """返回 (mtime_ns, size, etag, mime, data) 或 None。"""
    with _STATIC_CACHE_LOCK:
        cached = _STATIC_CACHE.get(target)
    try:
        st = os.stat(target)
    except OSError:
        return None
    key = (st.st_mtime_ns, st.st_size, st.st_ino, st.st_ctime_ns)
    if cached is not None and cached[0] == key:
        with _STATIC_CACHE_LOCK:
            try:
                _STATIC_CACHE.move_to_end(target)
            except KeyError:
                pass
        return cached[1]
    ext = os.path.splitext(target)[1].lower()
    mime = {
        ".html": "text/html; charset=utf-8", ".js": "text/javascript; charset=utf-8",
        ".css": "text/css; charset=utf-8", ".png": "image/png", ".svg": "image/svg+xml",
        ".ico": "image/x-icon", ".json": "application/json; charset=utf-8",
    }.get(ext, "application/octet-stream")
    try:
        with open(target, "rb") as f:
            data = f.read()
    except OSError:
        return None
    etag = _content_tag(data)
    result = (st.st_mtime_ns, st.st_size, etag, mime, data)
    with _STATIC_CACHE_LOCK:
        _STATIC_CACHE[target] = (key, result)
        try:
            _STATIC_CACHE.move_to_end(target)
        except KeyError:
            pass
        while len(_STATIC_CACHE) > _STATIC_CACHE_MAX:
            _STATIC_CACHE.popitem(last=False)
    return result


def _content_tag(data):
    return '"' + hashlib.sha256(data).hexdigest() + '"'


@functools.lru_cache(maxsize=1)
def _static_config_meta():
    # 不随账号变化的格式能力/代码页只算一次；每次返回新容器，避免调用方写入污染缓存。
    formats = ["7z", "zip", "tar", "tar.gz", "tar.bz2", "tar.xz", "tar.zst", "gz", "bz2", "xz"]
    caps = {f: _yz_archive.archive_format_capabilities(f) for f in formats}
    return _yz_codec.codepage_choices(), tuple(formats), caps, ["rar", "rar5", "arj", "lzh", "iso", "cab", "wim"]


def _page_config(uid, admin=False):
    """首屏只需要本地设置和功能列表。目录 ACL 留给内置文件浏览器。"""
    home = ""
    for guess in sorted(glob.glob("/vol*/%d" % int(uid))):
        if re.fullmatch(r"/vol\d+/%d" % int(uid), guess) and os.path.isdir(guess):
            home = guess
            break
    codepages, formats, caps, extract_only = _static_config_meta()
    return {
        "ok": True, "app": _yz_config.APP_NAME,
        "codepages": [dict(c) if isinstance(c, dict) else c for c in codepages],
        "formats": list(formats),
        "archiveCapabilities": {f: dict(caps[f]) for f in formats},
        "extractOnly": list(extract_only),
        "home": home, "canSetParallel": _can_set_parallel(uid, admin=admin),
        "canRequestAccess": bool(os.environ.get("TRIM_API_TOKEN")),
        "settings": _yz_settings.get_settings(uid),
    }


_ASSETS = ("vendor/trimjs.js", "app.js", "style.css")


@functools.lru_cache(maxsize=2)
def _versioned_module(data, sdk_tag):
    # 模块的真实 import 与 HTML 中的预加载必须指向完全相同的 SDK 地址。
    data = data.replace(b"'./vendor/trimjs.js'", b"'./vendor/trimjs.js?v=" + sdk_tag[1:-1].encode() + b"'", 1)
    return _content_tag(data), data


def _asset(root, name):
    target = os.path.realpath(os.path.join(root, name))
    if not target.startswith(root + os.sep):
        return None
    item = _static_file(target)
    if not item:
        return None
    _, _, tag, mime, data = item
    if name == "app.js":
        sdk = _asset(root, "vendor/trimjs.js")
        if sdk:
            tag, data = _versioned_module(data, sdk[0])
    return tag, mime, data


@functools.lru_cache(maxsize=2)
def _render_entry(data, versions):
    # 入口只包含公开界面。版本取决于模板和实际引用的资源，同版本重新打包也能检测变化。
    for name, version in versions:
        ref = b'"' + name.encode() + b'"'
        data = data.replace(ref, ref[:-1] + b'?v=' + version.encode() + b'"')
    version = hashlib.sha256(data).hexdigest()
    data = data.replace(b'data-ui-version=""', b'data-ui-version="' + version.encode() + b'"', 1)
    return version, data


def _entry_html(root):
    template = _asset(root, "index.html")
    if not template:
        raise FileNotFoundError("index.html")
    versions = []
    for name in _ASSETS:
        asset = _asset(root, name)
        if asset:
            versions.append((name, asset[0][1:-1]))
    return _render_entry(template[2], tuple(versions))


@functools.lru_cache(maxsize=4)
def _entry_csp(html_bytes):
    # 内联脚本按 sha256 放行，不放行内联事件属性；宿主跨域 iframe 嵌入不受 frame-ancestors 限制。
    hashes = []
    for body in re.findall(rb"<script\b[^>]*>(.*?)</script>", html_bytes, re.S):
        if not body.strip():
            continue
        digest = base64.b64encode(hashlib.sha256(body).digest()).decode("ascii")
        hashes.append("'sha256-%s'" % digest)
    script_src = " ".join(["'self'"] + hashes)
    return ("default-src 'self'; script-src %s; style-src 'self' 'unsafe-inline'; "
            "img-src 'self' data: blob:; font-src 'self' data:; connect-src 'self'; "
            "object-src 'none'; base-uri 'self'" % script_src)


def _accepts_gzip(value):
    for item in value.lower().split(","):
        coding, *params = item.strip().split(";")
        if coding.strip() == "gzip":
            return not any(re.fullmatch(r"\s*q\s*=\s*0(?:\.0*)?\s*", p) for p in params)
    return False


@functools.lru_cache(maxsize=16)
def _compressed_asset(data):
    return gzip.compress(data, compresslevel=5, mtime=0)


def _uid_eq(a, b):
    try:
        return int(a) == int(b)
    except (TypeError, ValueError):
        return a is not None and str(a) == str(b)


def _get_owned_job(jid, uid):
    """从 JOBS 取任务并校验 owner（越权视为不存在）；须持 JOBS_LOCK。"""
    job = _yz_core.JOBS.get(jid)
    if job and job.get("uid") is not None and not _uid_eq(job["uid"], uid):
        return None
    return job


def _bad_request(handler, exc):
    """把业务参数异常信息作为 400 响应返回；本次请求已写响应则跳过。"""
    if getattr(handler, "_yz_responded", False):
        return
    _yz_http_helpers.error(handler, 400, str(exc))


def _fail_fixed(handler, code, exc, message="操作失败，请查看服务日志"):
    if getattr(handler, "_yz_responded", False):
        return
    _yz_http_helpers.log("接口内部错误: %r" % (exc,))
    _yz_http_helpers.error(handler, code, message)


def _value_error_as_400(fn):
    """未捕获的参数类型/取值错误统一转 400。"""
    @functools.wraps(fn)
    def wrapper(handler, data, uid):
        try:
            return fn(handler, data, uid)
        except (ValueError, TypeError, AttributeError) as exc:
            _bad_request(handler, exc)
        except Exception as exc:
            _fail_fixed(handler, 500, exc)
    return wrapper


def _exception_as_400(fn):
    """业务参数错误转 400，OSError/未预期异常只记日志并回固定文案，避免泄露内部路径。"""
    @functools.wraps(fn)
    def wrapper(handler, data, uid):
        try:
            return fn(handler, data, uid)
        except (ValueError, TypeError, AttributeError) as exc:
            _bad_request(handler, exc)
        except Exception as exc:
            _fail_fixed(handler, 400, exc)
    return wrapper


@contextlib.contextmanager
def _sync_user_quota(uid):
    key = str(uid)
    with _sync_uid_lock:
        if _sync_uid_counts[key] >= _SYNC_UID_MAX:
            raise _SyncQuotaExceeded()
        _sync_uid_counts[key] += 1
    try:
        yield
    finally:
        with _sync_uid_lock:
            _sync_uid_counts[key] -= 1
            if _sync_uid_counts[key] <= 0:
                del _sync_uid_counts[key]


class _SyncQuotaExceeded(Exception):
    pass


def _remove_queued_jobs(jid):
    """摘除等待队列中的指定任务（调用方须持有 PARALLEL_LOCK）；返回是否摘除成功。"""
    removed = False
    for queued in [item for item in _yz_core._JOB_QUEUE if item[0] == jid]:
        try:
            _yz_core._JOB_QUEUE.remove(queued)
            removed = True
        except ValueError:
            pass
    return removed


def _cancel_job_procs(procs):
    """取消任务时终止子进程（terminate 等 5 秒，超时 kill）；返回是否有进程被确认停止。"""
    alive = []
    for p in procs:
        if p is None:
            continue
        try:
            if p.poll() is None:
                alive.append(p)
        except Exception:
            # poll 异常时仍交给 stop_procs 尽力 terminate/wait/kill。
            alive.append(p)
    if not alive:
        return False
    _yz_core.stop_procs(alive, timeout=5, kill_wait=True)
    stopped = False
    for p in alive:
        try:
            if p.poll() is not None:
                stopped = True
        except Exception:
            pass
    return stopped


def _resubmit_job(job, params, uid, **overrides):
    """按任务种类重建并提交新任务，返回新任务 id。"""
    kind = job["kind"].lstrip("/")
    if kind.startswith("api/"):
        kind = kind[4:]
    route_fn = {"extract": _yz_extract.do_extract, "archive": _yz_archive.do_archive, "test": _yz_extract.do_test_archive}.get(kind)
    if route_fn is None:
        raise ValueError("该任务类型不支持重试")
    submit_params = dict(params)
    submit_params["uid"] = int(uid)
    submit_params.update(overrides)
    new_id = _yz_jobs.new_job(job["kind"], job.get("title", ""), uid, submit_params)
    if job.get("_retry_identity"):
        with _yz_core.JOBS_LOCK:
            _yz_core.JOBS[new_id].update(_retry_identity=job["_retry_identity"], _retry_nested=True)
    if job.get("_volume_set"):
        with _yz_core.JOBS_LOCK:
            _yz_core.JOBS[new_id]["_volume_set"] = job["_volume_set"]
            _yz_core.JOBS[new_id]["_volume_cleanup"] = job.get("_volume_cleanup", False)
        route_fn = _yz_batch.do_volume_set
    if isinstance(job.get("_settings_snapshot"), dict):
        with _yz_core.JOBS_LOCK:
            _yz_core.JOBS[new_id]["_settings_snapshot"] = dict(job["_settings_snapshot"])
    try:
        _yz_jobs.submit_job(new_id, route_fn, submit_params)
    except Exception:
        with _yz_core.PARALLEL_LOCK:
            _remove_queued_jobs(new_id)
        with _yz_core.JOBS_LOCK:
            job = _yz_core.JOBS.get(new_id)
            if job and not job.get("done"):
                job.update(done=True, ok=False, error="任务提交失败", errorCode="io",
                           finished=time.time(), queued=False)
                _yz_core.JOBS.pop(new_id, None)
        raise
    return new_id


def _resubmit_after_retry(job, params, uid, **overrides):
    """成功重提后移除旧记录，避免留下无按钮可操作的失败记录；失败时恢复可重试状态。"""
    old_id = job.get("id")
    try:
        new_id = _resubmit_job(job, params, uid, **overrides)
    except Exception:
        with _yz_core.JOBS_LOCK:
            _clear_job_retry_claim(job)
        raise
    with _yz_core.JOBS_LOCK:
        _yz_core.JOBS.pop(old_id, None)
    return new_id


class _RetryInProgress(ValueError):
    pass


def _claim_job_retry(job):
    """须持 JOBS_LOCK：统一重试认领，两个入口共用 _retrying 与 passwordRetried 防并发双提。"""
    if job.get("_retrying") or job.get("passwordRetried"):
        raise _RetryInProgress("该任务正在重新提交，请稍候")
    job["_retrying"] = True
    job["passwordRetried"] = True


def _clear_job_retry_claim(job):
    if job is not None:
        job.pop("_retrying", None)
        job.pop("passwordRetried", None)


def retry_job_with_password(jid, uid, password, encoding):
    """为缺密码任务补密码并重提，返回新任务 id；旧记录在重提成功后移除。"""
    if not isinstance(password, str) or not password:
        raise ValueError("密码必须是非空字符串")
    busy = False
    with _yz_core.JOBS_LOCK:
        job = _get_owned_job(jid, uid)
        params = _yz_jobs._unseal_job_params(job.get("params")) if job else None
        if not job or job.get("ok") or not job.get("needPassword") or params is None:
            job = None
        else:
            try:
                _claim_job_retry(job)
            except _RetryInProgress:
                job, busy = None, True
    if busy:
        raise _RetryInProgress("该任务正在重新提交，请稍候")
    if job is None:
        raise ValueError("该任务当前不接受密码重试")
    return _resubmit_after_retry(job, params, uid, password=password,
                                 passwordEncoding=encoding if isinstance(encoding, str) else "")


def retry_failed_job(jid, uid):
    """重试已失败且保留参数的任务（磁盘空间不足、权限、冲突等处理后直接重提）。"""
    busy = False
    with _yz_core.JOBS_LOCK:
        job = _get_owned_job(jid, uid)
        if job is not None and job.get("needPassword"):
            raise ValueError("密码必须是非空字符串")
        if job is not None and job.get("needConfirm"):
            raise ValueError("该任务需要先确认体积超限")
        params = _yz_jobs._unseal_job_params(job.get("params")) if job else None
        if not job or not params or not _yz_jobs._failed_retryable(job):
            job = None
        else:
            try:
                _claim_job_retry(job)
            except _RetryInProgress:
                job, busy = None, True
    if busy:
        raise _RetryInProgress("该任务正在重新提交，请稍候")
    if job is None:
        raise ValueError("该任务当前不能重试")
    return _resubmit_after_retry(job, params, uid)


_admissions = {}
_admission_lock = threading.Lock()


def _reserve(uid, count):
    with _admission_lock, _yz_core.JOBS_LOCK:
        busy = sum(j.get("uid") == str(uid) and not j.get("done") for j in _yz_core.JOBS.values())
        if busy + count + _admissions.get(uid, 0) > _yz_core.JOB_MAX:
            return False
        _admissions[uid] = _admissions.get(uid, 0) + count
        return True

def _release_admission(uid, count):
    with _admission_lock:
        _admissions[uid] -= count
        if not _admissions[uid]:
            del _admissions[uid]


@_value_error_as_400
def _post_downloads(handler, data, uid):
    if handler.headers.get_content_type() != "application/json":
        raise ValueError("下载联动只接受 JSON 请求")
    try:
        result = downloads.download_action(str(int(uid)), data)
    except (OSError, KeyError):
        raise ValueError("无法读取下载器或保存配置，请检查应用状态") from None
    _yz_http_helpers.json_response(handler, 200, {"ok": True, **result})


@_value_error_as_400
def _post_settings(handler, data, uid):
    patch = {key: data[key] for key in _yz_settings.FEATURE_DEFAULTS if key in data}
    if not patch:
        _yz_http_helpers.error(handler, 400, "没有可更新的设置项")
        return
    updated = _yz_settings.update_settings(patch, uid)
    _yz_http_helpers.json_response(handler, 200, {"ok": True, "settings": updated})
    return

def _post_job_password(handler, data, uid):  # 路由异常由 do_POST 统一兜底为 500 JSON 固定文案
    # 内层包等待用户输入密码：提交密码继续或跳过该包；校验 promptId 防止过期提交。
    jid = data.get("id", "")
    raw_action = data.get("action") or "ok"
    if not isinstance(raw_action, str):
        _yz_http_helpers.error(handler, 400, "无效的 action")
        return
    action = raw_action.strip().lower()
    pwd = data.get("password")
    enc = data.get("passwordEncoding")
    err = None
    response = None
    with _yz_core.JOBS_LOCK:
        job = _get_owned_job(jid, uid)
        wait = job.get("_pwd_wait") if job else None
        prompt_id = wait.get("promptId") if wait else None
        if (not job or not wait or prompt_id != data.get("promptId")
                or wait.get("event") is None):
            err = (400, "该任务当前不需要输入密码")
        elif wait.get("result") is not None:
            err = (409, "该密码提示已处理，请等待任务继续")
        elif action in ("skip", "cancel", "cancelled"):
            wait["result"] = {"action": "skip"}
            wait["event"].set()
            response = {"ok": True, "action": "skip"}
        elif not isinstance(pwd, str) or not pwd:
            err = (400, "密码必须是非空字符串")
        elif enc is not None and not isinstance(enc, str):
            err = (400, "passwordEncoding 必须是字符串")
        else:
            wait["result"] = {"action": "ok", "password": pwd,
                              "passwordEncoding": (enc or "").strip()}
            wait["event"].set()
            response = {"ok": True, "action": "ok"}
    if err is not None:
        _yz_http_helpers.error(handler, *err)
        return
    _yz_http_helpers.json_response(handler, 200, response)
    return

def _post_jobs_clear(handler, data, uid):
    selected = data.get("ids")
    if selected is not None and (not isinstance(selected, list) or
                                 any(not isinstance(i, str) for i in selected)):
        _yz_http_helpers.error(handler, 400, "无效的任务列表")
        return
    selected_set = set(selected) if selected is not None else None
    with _yz_core.JOBS_LOCK:
        ids = [j for j, v in _yz_core.JOBS.items() if _yz_jobs._clearable(v) and _uid_eq(v.get("uid"), uid)
               and (selected_set is None or j in selected_set)]
        if not data.get("preview"):
            for jid in ids:
                _yz_core.JOBS.pop(jid, None)
    _yz_http_helpers.json_response(handler, 200, {"ok": True, "ids": ids})
    return

@_value_error_as_400
def _post_parallel(handler, data, uid):
    action = data.get("action") or "get"
    if action == "set":
        if not _can_set_parallel(uid, admin=_request_is_admin(handler)):
            _yz_http_helpers.error(handler, 403, "只有飞牛管理员或获授权账号可以修改全局并发")
            return
        try:
            n = _yz_core.set_parallel(data.get("max"))
        except ValueError as exc:
            # 已回 400 须立刻 return，否则 n 未绑定抛错并重复写响应。
            _yz_http_helpers.error(handler, 400, str(exc))
            return
        _yz_jobs.pump_jobs()
        _yz_http_helpers.json_response(handler, 200, {"ok": True, "max": n, **_yz_jobs.job_queue_info()})
        return
    _yz_http_helpers.json_response(handler, 200, {"ok": True, **_yz_jobs.job_queue_info()})
    return

def _post_batch_precheck(handler, data, uid):
    paths = data.get("paths")
    if not isinstance(paths, list) or not paths:
        _yz_http_helpers.error(handler, 400, "paths 必须是非空数组")
        return
    key = (str(uid), data.get("id") or uuid.uuid4().hex)
    event = threading.Event()
    with _precheck_lock:
        if key in _prechecks:
            _yz_http_helpers.error(handler, 409, "重复预检")
            return
        _prechecks[key] = event
    try:
        with _sync_user_quota(uid):
            # precheck_batch 内部逐个占用同步槽，外层不重复占槽。
            result = _yz_extract.precheck_batch(
                paths, password=data.get("password") or "",
                password_encoding=data.get("passwordEncoding") or "",
                codepage=data.get("codepage") or "", uid=uid, cancel=event)
    except _SyncQuotaExceeded:
        _yz_http_helpers.error(handler, 429, "当前账号同步预检请求过多，请稍后重试")
        return
    except TimeoutError:
        _yz_http_helpers.error(handler, 503, "服务繁忙，请稍后重试")
        return
    except ValueError as exc:
        _yz_http_helpers.error(handler, 400, str(exc))
        return
    except Exception as exc:
        _fail_fixed(handler, 400, exc, "预检失败，请查看服务日志")
        return
    finally:
        with _precheck_lock:
            _prechecks.pop(key, None)
    _yz_http_helpers.json_response(handler, 200, result)
    return

def _post_batch_extract(handler, data, uid):
    if data.get("members") is not None or "selection" in data:
        _yz_http_helpers.error(handler, 400, "批量解压不接受成员选择，请逐包选择")
        return
    paths = data.get("paths")
    if not isinstance(paths, list) or not paths:
        _yz_http_helpers.error(handler, 400, "paths 必须是非空数组")
        return
    if not all(isinstance(p, str) and p for p in paths):
        _yz_http_helpers.error(handler, 400, "批次路径不能为空")
        return
    ids, requests = [], []
    # 批次提交时统一读取并固定设置快照；子任务与配对任务都只使用该快照。
    base_settings = _yz_settings.get_settings(uid)
    try:
        for path_item in paths:
            params = dict(data)
            params.pop("paths", None)
            params["path"] = path_item
            params["uid"] = data["uid"]  # 保持与通用 /api/extract 一致的 int uid
            # autoRename 以用户勾选为准；未传时保持旧的批量默认（自动重命名）。
            params["autoRename"] = bool(data.get("autoRename", True))
            # 每个子任务用各自压缩包文件名作标题，与单个解压「解压 xxx.zip」一致，队列里一眼看出是哪一包。
            file_title = "解压 " + os.path.basename(str(path_item))
            jid = _yz_jobs.new_job("extract", file_title, uid, params)
            ids.append(jid)
            requests.append(params)
    except Exception:
        with _yz_core.JOBS_LOCK:
            for jid in ids:
                job = _yz_core.JOBS.get(jid)
                if job and not job.get("done"):
                    job.update(done=True, ok=False, cancelled=True, queued=False,
                               error="批量任务创建失败", finished=time.time())
                    _yz_core.JOBS.pop(jid, None)
        raise
    prefs = dict(base_settings)
    opts = data.get("options")
    if isinstance(opts, dict):
        for key in ("recursiveExtract", "pairVolumes", "cleanupNested"):
            if type(opts.get(key)) is bool:
                prefs[key] = opts[key]
        if isinstance(opts.get("keepOriginal"), bool):
            prefs["deleteOriginal"] = not opts["keepOriginal"]
    batch = _yz_batch.ExtractionBatch(uid, ids, prefs)
    batch.settings_snapshot = dict(base_settings)
    batch.options = dict(opts) if isinstance(opts, dict) else {}
    with _yz_core.JOBS_LOCK:
        for jid in ids:
            _yz_core.JOBS[jid]["_batch"] = batch
            _yz_core.JOBS[jid]["batchId"] = ids[0]
            _yz_core.JOBS[jid]["_settings_snapshot"] = dict(base_settings)
    for jid, params in zip(ids, requests):
        _yz_jobs.submit_job(jid, _yz_extract.do_extract, params)
    _yz_http_helpers.json_response(handler, 202, {"ok": True, "ids": ids, "count": len(ids)})
    return

def _post_cancel(handler, data, uid):
    jid = data.get("id", "")
    with _yz_core.JOBS_LOCK:
        job = _get_owned_job(jid, uid)
        terminal = bool(job and job.get("done"))
        committing = bool(job and (job.get("_cleanup_committing") or job.get("_batch_accounted")))
        if not job or terminal or committing:
            procs, proc, wait = [], None, None
        else:
            # 状态与 wait/procs 快照在同一把锁下读取，避免错过任务线程刚登记的等待或进程。
            job["cancelled"] = True
            procs = list(job.get("procs") or [])
            proc = job.get("proc")
            wait = job.get("_pwd_wait")
            if wait is not None and wait.get("event") is not None:
                try:
                    wait["event"].set()
                except Exception:
                    pass
    if not job:
        _yz_http_helpers.json_response(handler, 200, {"ok": True, "cancelled": False, "stopped": False})
        return
    if terminal:
        _yz_http_helpers.json_response(handler, 200, {"ok": True, "cancelled": False, "done": True, "stopped": False})
        return
    if committing:
        _yz_http_helpers.error(handler, 409, "任务已进入最终提交阶段，无法停止")
        return
    # 排队中直接摘除，并同步收尾状态，避免永久留在队列中无法回收。
    with _yz_core.PARALLEL_LOCK:
        removed = _remove_queued_jobs(jid)
        if removed:
            _yz_core._job_update(job, done=True, finished=time.time(),
                        error="任务已取消", queued=False)
    if removed:
        _yz_jobs._activity.set()
        _yz_core._job_pop(job, "params")
        _yz_batch._finish_batch_job(job)
    if proc and proc not in procs:
        procs.append(proc)
    stopped = _cancel_job_procs(procs)
    _yz_http_helpers.json_response(handler, 200, {"ok": True, "cancelled": True, "stopped": stopped})
    return

@_value_error_as_400
def _post_resolve_confirm(handler, data, uid):
    # continue 带 sizeConfirmed 重提，cancel 标记取消；参数取服务端快照，刷新后仍可处理。
    jid = data.get("id", "")
    action = data.get("action") or "continue"
    with _yz_core.JOBS_LOCK:
        job = _get_owned_job(jid, uid)
        params = _yz_jobs._unseal_job_params(job.get("params")) if job else None
        is_pending = bool(job and job.get("needConfirm") and not job.get("confirmResolved"))
        if not job or not is_pending or params is None:
            job = None
        elif action in ("cancel", "cancelled"):
            # 兼容两种写法：前端发 "cancelled"、历史接口/测试用 "cancel"，二者都表示取消。
            job.update(confirmResolved="cancelled", cancelled=True, params=None,
                       error="任务已取消", done=True, finished=time.time(),
                       needConfirm=False)
        else:
            job.update(confirmResolved="continued", needConfirm=False,
                       error="用户已确认继续解压，任务已重新提交")
    if job is None:
        _yz_http_helpers.error(handler, 400, "该任务当前不接受确认处理")
        return
    if action in ("cancel", "cancelled"):
        _yz_http_helpers.json_response(handler, 200, {"ok": True, "action": "cancelled"})
        return
    # continue：待确认标记已在锁内消费，重复请求不会再重提。
    try:
        new_id = _resubmit_job(job, params, uid, sizeConfirmed=True)
    except ValueError as exc:
        with _yz_core.JOBS_LOCK:
            if _yz_core.JOBS.get(job["id"]) is job:
                job.update(confirmResolved=None, needConfirm=True)
        _yz_http_helpers.error(handler, 400, str(exc))
        return
    except Exception:
        with _yz_core.JOBS_LOCK:
            if _yz_core.JOBS.get(job["id"]) is job:
                job.update(confirmResolved=None, needConfirm=True)
        raise
    _yz_core._job_pop(job, "params")
    _yz_http_helpers.json_response(handler, 200, {"ok": True, "action": "continued", "id": new_id})
    return

@_value_error_as_400
def _post_job_retry(handler, data, uid):
    # 服务端保留任务参数：缺密码任务补密码重提，其他失败任务直接按原参数重提。
    jid = data.get("id", "")
    password = data.get("password")
    try:
        if isinstance(password, str) and password:
            new_id = retry_job_with_password(jid, uid, password,
                                             data.get("passwordEncoding") or "")
        else:
            new_id = retry_failed_job(jid, uid)
    except _RetryInProgress as exc:
        _yz_http_helpers.error(handler, 409, str(exc))
        return
    _yz_http_helpers.json_response(handler, 200, {"ok": True, "id": new_id})
    return


def _post_retry_password(handler, data, uid):
    # 密码错误后按任务 id 重试：参数与大小确认状态都在服务端任务里，页面刷新后也能提交；
    # 新密码只进入新任务的封存参数，旧任务作废，避免同一条需要密码任务被并发重复提交。
    jid = data.get("id", "")
    pwd = data.get("password")
    pwd_encoding = data.get("passwordEncoding") or ""
    if not isinstance(jid, str) or not jid:
        _yz_http_helpers.error(handler, 400, "缺少任务编号")
        return
    if not isinstance(pwd, str) or not pwd:
        _yz_http_helpers.error(handler, 400, "请输入密码")
        return
    if not isinstance(pwd_encoding, str):
        _yz_http_helpers.error(handler, 400, "密码编码必须是字符串")
        return
    busy = False
    with _yz_core.JOBS_LOCK:
        job = _get_owned_job(jid, uid)
        claimable = bool(job and job.get("done") and job.get("needPassword")
                         and not job.get("ok") and not job.get("cancelled"))
        raw_params = dict(job.get("params") or {}) if claimable else None
        retry_kind = job.get("kind", "") if claimable else ""
        retry_title = job.get("title", "") if claimable else ""
        if claimable:
            try:
                _claim_job_retry(job)
            except _RetryInProgress:
                claimable, busy = False, True
    if busy:
        _yz_http_helpers.error(handler, 409, "该任务正在重新提交，请稍候")
        return
    if not claimable:
        _yz_http_helpers.error(handler, 400, "该任务当前不接受重新输入密码")
        return
    kind = str(retry_kind).lstrip("/")
    if kind.startswith("api/"):
        kind = kind[4:]
    if kind not in ("extract", "archive"):
        with _yz_core.JOBS_LOCK:
            _clear_job_retry_claim(job)
        _yz_http_helpers.error(handler, 400, "该任务类型不支持重新输入密码")
        return
    try:
        params = _yz_jobs._unseal_job_params(raw_params)
    except Exception:
        params = None
    if params is None:
        with _yz_core.JOBS_LOCK:
            _clear_job_retry_claim(job)
        _yz_http_helpers.error(handler, 400, "该任务缺少可重试的提交参数")
        return
    params = dict(params)
    # 旧任务已按单包 id 定位，不能再携带批量 paths 导致一次重提整批包。
    params.pop("paths", None)
    try:
        new_id = _resubmit_job(job, params, uid, password=pwd,
                               passwordEncoding=pwd_encoding)
    except Exception as exc:
        with _yz_core.JOBS_LOCK:
            _clear_job_retry_claim(job)
        if isinstance(exc, ValueError):
            _yz_http_helpers.error(handler, 400, "重新提交密码失败: %s" % exc)
        else:
            _fail_fixed(handler, 500, exc, "重新提交密码失败，请查看服务日志")
        return
    with _yz_core.JOBS_LOCK:
        if _yz_core.JOBS.get(jid) is job:
            _yz_core.JOBS.pop(jid, None)
    _yz_http_helpers.json_response(handler, 200, {
        "ok": True, "id": new_id, "path": params.get("path") or "",
        "title": retry_title, "kind": retry_kind,
    })
    return


def _post_job_delete(handler, data, uid):
    """删除单条任务记录：已结束直接移除；未结束先停止，收尾由 worker 移除记录。"""
    jid = data.get("id")
    if not isinstance(jid, str) or not jid:
        _yz_http_helpers.error(handler, 400, "无效的任务编号")
        return
    procs, proc, wait_event = [], None, None
    with _yz_core.JOBS_LOCK:
        job = _get_owned_job(jid, uid)
        if not job:
            _yz_http_helpers.json_response(handler, 200, {"ok": True, "removed": False})
            return
        if job.get("done"):
            # 已完成记录优先直接删除；_batch_accounted 在批内任务结束后仍会保留，不能据此拒绝。
            _yz_core.JOBS.pop(jid, None)
            _yz_http_helpers.json_response(handler, 200, {"ok": True, "removed": True})
            return
        if job.get("_cleanup_committing") or job.get("_batch_accounted"):
            _yz_http_helpers.error(handler, 409, "任务正在最终提交或批次收尾，暂不能删除记录")
            return
        # 未结束任务：标记取消并请求停止，完成后由 worker 移除记录。
        job["cancelled"] = True
        job["_remove_record"] = True
        procs = list(job.get("procs") or [])
        proc = job.get("proc")
        wait = job.get("_pwd_wait")
        if isinstance(wait, dict) and wait.get("event") is not None:
            wait_event = wait.get("event")
    if wait_event is not None:
        try:
            wait_event.set()
        except Exception:
            pass
    # 排队中任务摘除队列并立即移除记录，避免留下等待中的记录。
    with _yz_core.PARALLEL_LOCK:
        removed = _remove_queued_jobs(jid)
    if removed:
        _yz_core._job_update(job, done=True, finished=time.time(),
                             error="任务已取消", queued=False)
        with _yz_core.JOBS_LOCK:
            _yz_core.JOBS.pop(jid, None)
        _yz_jobs._activity.set()
        _yz_core._job_pop(job, "params")
        _yz_batch._finish_batch_job(job)
        _yz_vault._unlink_many_quiet(_yz_core._job_pop(job, "tempfiles", []))
        _yz_http_helpers.json_response(handler, 200, {"ok": True, "removed": True})
        return
    if proc is not None and proc not in procs:
        procs.append(proc)
    _cancel_job_procs(procs)
    _yz_http_helpers.json_response(handler, 200, {"ok": True, "removed": False,
                                                  "cancelling": True})
    return

def _list_flight_key(data, paged=False, preview=False):
    """单飞仅合并纯列目录计算：按账号、归档身份、密码与编码区分，与分页/预览模式无关。"""
    try:
        password = data.get("password") or ""
        encoding = (data.get("passwordEncoding") or "").strip()
        pwd_arg = _yz_settings.sevenz_password_arg(password, encoding)
        base = _yz_listing._list_cache_key(data.get("path"), pwd_arg)
        if base is None:
            return None
        return (data.get("uid"), base, (data.get("codepage") or "").strip())
    except Exception:
        return None

def _post_list(handler, data, uid):
    # 列目录很快，直接返回结果而非任务 ID。
    job = _yz_jobs.ephemeral_job("list")
    preview = handler._path() == "/api/preview"
    try:
        with _sync_user_quota(uid):
            def _work():
                with _yz_jobs.sync_slot(timeout=15, uid=uid):
                    result, _auto_src = _yz_settings.auto_list_with_password(job, data)
                    return result
            # 单飞结果在返回时已浅拷贝；覆盖预览与列表分页索引必须在单飞外按各自 dest/members/paged 计算，
            # 避免并发预览不同目标目录时跟随者复用领队结果，同时尽早释放 sync_slot 重任务槽。
            listed = _yz_listing.list_flight(_list_flight_key(data), _work)
            if preview:
                result = _yz_extract.preview_overwrite(data, listed["entries"], uid)
            else:
                result = listed
                _yz_listing._compact_listing(result, uid, data.get("paged"))
    except _SyncQuotaExceeded:
        _yz_http_helpers.error(handler, 429, "当前账号同步请求过多，请稍后重试")
        return
    except _yz_http_helpers.PasswordRequired as exc:
        _yz_http_helpers.error(handler, 401, str(exc), needPassword=True)
        return
    except TimeoutError:
        _yz_http_helpers.error(handler, 503, "服务繁忙，请稍后重试")
        return
    except ValueError as exc:
        _yz_http_helpers.error(handler, 400, str(exc))
        return
    except Exception as exc:
        _fail_fixed(handler, 400, exc)
        return
    finally:
        # /api/list 不经过 worker()，临时 SFX 切片在这里清理。
        _yz_vault._unlink_many_quiet(job.pop("tempfiles", []))
    result["ok"] = True
    _yz_http_helpers.json_response(handler, 200, result)
    return


def _post_probe(handler, data, uid):
    try:
        with _sync_user_quota(uid):
            with _yz_jobs.sync_slot(timeout=15, uid=uid):
                result = _yz_extract.probe_archive(data.get("path"), uid)
    except _SyncQuotaExceeded:
        _yz_http_helpers.error(handler, 429, "当前账号同步请求过多，请稍后重试")
        return
    except TimeoutError:
        _yz_http_helpers.error(handler, 503, "服务繁忙，请稍后重试")
        return
    except ValueError as exc:
        _yz_http_helpers.error(handler, 400, str(exc))
        return
    except Exception as exc:
        _fail_fixed(handler, 400, exc)
        return
    result["ok"] = True
    _yz_http_helpers.json_response(handler, 200, result)
    return

@_exception_as_400
def _post_browse(handler, data, uid):
    raw_path = data.get("path")
    raw_query = data.get("query")
    raw_dirs = data.get("dirsOnly", False)
    if raw_path is not None and not isinstance(raw_path, str):
        raise ValueError("path 必须是字符串")
    if raw_query is not None and not isinstance(raw_query, str):
        raise ValueError("query 必须是字符串")
    if type(raw_dirs) is not bool:
        raise ValueError("dirsOnly 必须是布尔值")
    result = _yz_pathutil.browse_dirs(raw_path or "", uid, offset=data.get("offset", 0),
                         limit=data.get("limit", 0), query=raw_query or "",
                         dirs_only=raw_dirs)
    result["ok"] = True
    _yz_http_helpers.json_response(handler, 200, result)

@_exception_as_400
def _post_stat(handler, data, uid):
    items = _yz_pathutil.stat_sources(data.get("paths") or [], uid)
    _yz_http_helpers.json_response(handler, 200, {"ok": True, "items": items})
    return

def _post_vault(handler, data, uid):
    action = data.get("action") or "list"
    try:
        label = data.get("label")
        if label is not None and not isinstance(label, str):
            raise ValueError("label 必须是字符串")
        existed = False
        if action == "list":
            items = _yz_vault.vault_list(uid)
        elif action == "match":
            pwd = data.get("password")
            if not isinstance(pwd, str) or not pwd:
                _yz_http_helpers.error(handler, 400, "密码必须是非空字符串")
                return
            enc = data.get("encoding")
            if enc is not None and not isinstance(enc, str):
                _yz_http_helpers.error(handler, 400, "密码编码必须是字符串")
                return
            item = _yz_vault.vault_match(uid, pwd, enc or "")
            _yz_http_helpers.json_response(handler, 200, {"ok": True, "item": item})
            return
        elif action == "import":
            incoming = data.get("items")
            if not isinstance(incoming, list) or not (0 < len(incoming) <= _yz_vault.VAULT_MAX):
                raise ValueError("无效的密码库或条目数量")
            with _yz_vault.VAULT_LOCK:
                db = _yz_vault._vault_load()
                items = db.setdefault(_yz_vault._vault_key(uid), [])
                seen = {(it.get("password"), _yz_vault.vault_entry_encoding(it))
                        for it in items if isinstance(it, dict)}
                for row in incoming:
                    if (not isinstance(row, dict) or not isinstance(row.get("password"), str)
                            or not row["password"] or not isinstance(row.get("label"), str)):
                        raise ValueError("条目格式错误")
                    enc_raw = row.get("encoding")
                    if enc_raw is not None and not isinstance(enc_raw, str):
                        raise ValueError("条目编码格式错误")
                    enc = _yz_vault.vault_normalize_encoding(enc_raw, row["password"])
                    if (row["password"], enc) not in seen:
                        label = _yz_vault._vault_unique_label(
                            _yz_vault._vault_normalize_label(row["label"]), items)
                        items.append(dict(id=uuid.uuid4().hex[:10], label=label,
                                          password=row["password"], encoding=enc))
                        seen.add((row["password"], enc))
                if len(items) > _yz_vault.VAULT_MAX:
                    raise ValueError("导入后超过容量，未保存")
                _yz_vault._vault_save(db)
        elif action == "reveal":
            item = next((it for it in _yz_vault.vault_list(uid) if it["id"] == data.get("id")), None)
            if not item:
                _yz_http_helpers.error(handler, 404, "密码条目已失效")
            else:
                _yz_http_helpers.json_response(handler, 200, {"ok": True, "password": item["password"],
                    "encoding": _yz_vault.vault_entry_encoding(item)})
            return
        elif action == "save":
            pwd = data.get("password")
            # API 边界校验类型：非字符串会让 _vault_enc 原样返回而明文落盘。
            if not isinstance(pwd, str) or not pwd:
                _yz_http_helpers.error(handler, 400, "密码必须是非空字符串")
                return
            enc = data.get("encoding", "")
            if enc is not None and not isinstance(enc, str):
                _yz_http_helpers.error(handler, 400, "密码编码必须是字符串")
                return
            is_new = _yz_vault.vault_remember(uid, pwd, data.get("label"), encoding=enc or "")
            items = _yz_vault.vault_list(uid)
            existed = not is_new
        elif action == "update":
            pwd = data.get("password")
            if not isinstance(pwd, str) or not pwd:
                _yz_http_helpers.error(handler, 400, "密码必须是非空字符串")
                return
            has_enc = "encoding" in data and data.get("encoding") is not None
            enc = data.get("encoding")
            if has_enc and not isinstance(enc, str):
                _yz_http_helpers.error(handler, 400, "密码编码必须是字符串")
                return
            if not _yz_vault.vault_update(uid, data.get("id"), pwd, data.get("label"),
                                          merge=False, encoding=enc if has_enc else None):
                _yz_http_helpers.error(handler, 400, "没有找到要修改的密码条目")
                return
            items = _yz_vault.vault_list(uid)
        elif action == "delete":
            _yz_vault.vault_forget(uid, data.get("id"))
            items = _yz_vault.vault_list(uid)
        else:
            _yz_http_helpers.error(handler, 400, "未知操作: %s" % action)
            return
    except ValueError as exc:
        _yz_http_helpers.error(handler, 400, str(exc))
        return
    except Exception as exc:
        _fail_fixed(handler, 500, exc, "密码库操作失败，请查看服务日志")
        return
    safe = [{"id": it.get("id"), "label": it.get("label"),
             "encoding": _yz_vault.vault_entry_encoding(it)} for it in items]
    _yz_http_helpers.json_response(handler, 200, {"ok": True, "items": safe, "capacity": _yz_vault.VAULT_MAX,
                              "existed": existed})
    return

def _post_recover(handler, data, uid):
    try:
        restored = _yz_commit.restore(uid, data.get("id", ""))
        _yz_http_helpers.json_response(handler, 200, {"ok": True, "paths": restored})
    except ValueError as exc:
        _yz_http_helpers.error(handler, 400, "恢复未完成，请核对恢复目录：" + str(exc))
    except Exception as exc:
        _fail_fixed(handler, 400, exc, "恢复未完成，请核对恢复目录")
    return


def _post_cancel_precheck(handler, data, uid):
    with _precheck_lock:
        event = _prechecks.get((str(uid), data.get("id")))
        if event:
            event.set()
    _yz_http_helpers.json_response(handler, 200, {"ok": True})
    return


def _post_prioritize(handler, data, uid):
    jid = data.get("id")
    with _yz_core.JOBS_LOCK:
        job = _get_owned_job(jid, uid) if isinstance(jid, str) else None
        own = bool(job)
    moved = False
    if own:
        with _yz_core.PARALLEL_LOCK:
            queued = next((v for v in _yz_core._JOB_QUEUE if v[0] == jid), None)
            if queued:
                _yz_core._JOB_QUEUE.remove(queued)
                _yz_core._JOB_QUEUE.appendleft(queued)
                moved = True
    _yz_http_helpers.json_response(handler, 200, {"ok": True, "moved": moved})
    return


def _post_retry_nested(handler, data, uid):
    try:
        jid = _yz_nested.retry_nested(data.get("id"), data.get("token"), uid)
    except ValueError as exc:
        _yz_http_helpers.error(handler, 400, str(exc))
        return
    except Exception as exc:
        _fail_fixed(handler, 400, exc)
        return
    _yz_http_helpers.json_response(handler, 200, {"ok": True, "id": jid})
    return


def _post_list_page(handler, data, uid):
    try:
        data["path"] = _yz_pathutil.safe_path(data["path"], must_exist=True)
        if _yz_acl.acl_denied(data["path"], uid):
            raise ValueError("没有归档读取权限")
        result = _yz_listing.list_page(data, uid)
        _yz_http_helpers.json_response(handler, 200, {"ok": True, **result})
    except (TypeError, ValueError, KeyError) as exc:
        _yz_http_helpers.error(handler, 400, str(exc))
    except Exception as exc:
        _fail_fixed(handler, 400, exc)
    return


@_value_error_as_400
def _post_authorizations(handler, data, uid):
    action = data.get("action", "list")
    # 飞牛管理员身份统一由网关注入的 X-Trim-Isadmin 头确认：服务端只监听 0600 的
    # unix socket（默认仅属主网关可连），客户端无法直连伪造此头；飞牛管理员不一定是 uid 0。
    admin = _request_is_admin(handler)
    if action != "list" and handler.headers.get("Content-Type", "").split(";")[0].strip().lower() != "application/json":
        raise ValueError("请使用 JSON 请求")
    if action in ("verify", "check-files", "check-delete"):
        paths = data.get("paths")
        if not isinstance(paths, list) or not 1 <= len(paths) <= 200:
            raise ValueError("一次请检查 1–200 项路径")
        verified = []
        for raw in paths:
            path = _yz_pathutil.safe_path(raw)
            if path != raw or "\0" in path:
                raise ValueError("请使用规范路径，不要使用符号链接")
            if action == "check-delete":
                if not _yz_acl.may_remove_original(path, uid):
                    raise ValueError("没有原包写入、删除或所在目录写入权限，请选择「本次保留原包」并重试")
            elif _yz_acl._single_file(path, uid, verify=action in ("verify", "check-files")):
                verified.append(path)
        _yz_http_helpers.json_response(handler, 200, {"ok": True, "files": verified})
        return
    if action not in ("list", "revoke", "revoke-shared"):
        raise ValueError("未知的授权操作")
    shared = action == "revoke-shared"
    if shared and not admin:
        _yz_http_helpers.error(handler, 403, "只有飞牛管理员能撤销共享授权")
        return
    path = None if action == "list" else data.get("path")
    if action != "list" and (not isinstance(path, str) or not path):
        raise ValueError("请指定要撤销的授权目录")
    result = _yz_acl.authorizations(uid, path, admin=admin, shared=shared)
    _yz_http_helpers.json_response(handler, 200, result)


# do_POST 路由表：path → (handler, data, uid)；公共鉴权与 404 在 do_POST 统一处理，
# /api/extract、/api/archive 留在末尾。
_POST_ROUTES = {
    "/api/list-page": _post_list_page,
    "/api/retry-nested": _post_retry_nested,
    "/api/prioritize": _post_prioritize,
    "/api/cancel-precheck": _post_cancel_precheck,
    "/api/recover": _post_recover,
    "/api/downloads": _post_downloads,
    "/api/settings": _post_settings,
    "/api/job-password": _post_job_password,
    "/api/jobs/clear": _post_jobs_clear,
    "/api/job-delete": _post_job_delete,
    "/api/parallel": _post_parallel,
    "/api/batch-precheck": _post_batch_precheck,
    "/api/batch-extract": _post_batch_extract,
    "/api/cancel": _post_cancel,
    "/api/resolve-confirm": _post_resolve_confirm,
    "/api/job-retry": _post_job_retry,
    "/api/retry-password": _post_retry_password,
    "/api/list": _post_list,
    "/api/preview": _post_list,
    "/api/probe": _post_probe,
    "/api/browse": _post_browse,
    "/api/stat": _post_stat,
    "/api/vault": _post_vault,
    "/api/authorizations": _post_authorizations,
}

class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    # 空闲 keep-alive 与慢速请求体限时断开，防止 64 个请求槽被长挂连接耗尽。
    timeout = 15

    def log_message(self, fmt, *args):
        # UnixStreamServer 的 client_address 是字符串，address_string() 不能用。
        client = str(self.client_address) if self.client_address else "-"
        _yz_http_helpers.log("%s - %s" % (client, fmt % args))

    def _path(self):
        raw = urllib.parse.urlsplit(self.path).path
        if _yz_config.GATEWAY_PREFIX and raw.startswith(_yz_config.GATEWAY_PREFIX + "/"):
            raw = raw[len(_yz_config.GATEWAY_PREFIX):]
        elif _yz_config.GATEWAY_PREFIX and raw == _yz_config.GATEWAY_PREFIX:
            raw = "/"
        return urllib.parse.unquote(raw)

    def _uid(self):
        uid = self.headers.get("X-Trim-Userid", "")
        # 仅本地开发关 ACL 时补默认 uid；有 token 时忽略开发开关。
        if not uid and _yz_acl._dev_no_acl():
            return "1000"
        if _yz_core.valid_uid(uid):
            return str(int(uid))
        return uid

    def do_GET(self):
        self._yz_responded = False
        try:
            self._do_GET()
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True
        except Exception as exc:
            self.close_connection = True
            _yz_http_helpers.log("GET 请求未处理异常 %s: %s" % (self.path, exc))
            if not getattr(self, "_yz_responded", False):
                try:
                    _yz_http_helpers.error(self, 500, "服务器内部错误")
                except OSError:
                    pass

    def _do_GET(self):
        path = self._path()
        if path == "/api/ping":
            # 界面探活用，不起子进程，可频繁调用。
            _yz_http_helpers.json_response(self, 200, {"ok": True, "app": _yz_config.APP_NAME})
            return
        if path == "/api/recoveries":
            uid = self._uid()
            if not _yz_core.valid_uid(uid):
                _yz_http_helpers.error(self, 401, "无效账号")
                return
            _yz_http_helpers.json_response(self, 200, {"ok": True, "items": _yz_commit.recoveries(uid)})
            return
        if path in ("/api/config", "/api/browse-roots"):
            uid = self._uid()
            if not _yz_core.valid_uid(uid):
                _yz_http_helpers.error(self, 401, "缺少有效的网关用户身份")
                return
            if path == "/api/browse-roots":
                data = {"ok": True, "browseRoots": _yz_pathutil.authorized_roots(uid)}
            else:
                data = _page_config(uid, admin=_request_is_admin(self))
                query = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
                if query.get("startup") == ["1"]:
                    data["deferBrowseRoots"] = True
                    data["uiVersion"] = _entry_html(os.path.realpath(_yz_config.WWW_DIR))[0]
                else:
                    data["browseRoots"] = _yz_pathutil.authorized_roots(uid)
            _yz_http_helpers.json_response(self, 200, data)
            return
        if path in ("/api/jobs", "/api/job", "/api/job/log"):
            uid = self._uid()
            if not _yz_core.valid_uid(uid):
                _yz_http_helpers.error(self, 401, "缺少有效的网关用户身份")
                return
        if path == "/api/jobs":
            query = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
            compact = query.get("compact") == ["1"]
            if compact:
                raw_limit = query.get("limit", [""])[0]
                limit = min(200, int(raw_limit)) if raw_limit.isdigit() and len(raw_limit) <= 6 else 40
                rows, more = _yz_jobs.list_jobs_page(uid, True, limit)
                r = {"ok": True, "jobs": rows, "batches": _yz_jobs.job_batches(uid), "more": more}
                if query.get("since"):
                    since_ids = set(query["since"][0].split(","))
                    r["ids"] = [j["id"] for j in rows]
                    r["jobs"] = [j for j in rows if not j["clearable"]
                                 or j["id"] not in since_ids]
            else:
                rows = _yz_jobs.list_jobs(uid, False)
                r = {"ok": True, "jobs": rows, "batches": _yz_jobs.job_batches(uid)}
            r.update(_yz_jobs.job_queue_info())
            if "downloads" in query:
                snapshot = downloads.download_snapshot(uid, query["downloads"][0])
                if snapshot:
                    r["downloads"] = snapshot
            _yz_http_helpers.json_response(self, 200, r)
            return
        if path == "/api/job":
            q = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
            jid = q.get("id", [""])[0]
            view = _yz_jobs.job_view(jid, uid)
            if not view:
                _yz_http_helpers.error(self, 404, "任务不存在")
            else:
                _yz_http_helpers.json_response(self, 200, {"ok": True, "job": view})
            return
        if path == "/api/job/log":
            # 按需取完整日志（轮询只回末尾 60 行）。
            q = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
            jid = q.get("id", [""])[0]
            with _yz_core.JOBS_LOCK:
                job = _get_owned_job(jid, uid)
                lines = list(job["log"]) if job else None
            if lines is None:
                _yz_http_helpers.error(self, 404, "任务不存在")
            else:
                _yz_http_helpers.json_response(self, 200, {"ok": True, "log": lines})
            return
        if path.startswith("/api/"):
            _yz_http_helpers.error(self, 404, "未知接口")
            return
        rel = path.lstrip("/") or "index.html"
        www_root = os.path.realpath(_yz_config.WWW_DIR)
        target = os.path.realpath(os.path.join(_yz_config.WWW_DIR, rel))
        if not target.startswith(www_root + os.sep) and target != www_root:
            _yz_http_helpers.error(self, 403, "forbidden")
            return
        if os.path.isdir(target):
            target = os.path.realpath(os.path.join(target, "index.html"))
            if not target.startswith(www_root + os.sep):
                _yz_http_helpers.error(self, 403, "forbidden")
                return
        if not os.path.isfile(target):
            _yz_http_helpers.error(self, 404, "not found")
            return
        name = os.path.relpath(target, www_root)
        asset = _asset(www_root, name)
        if asset is None:
            _yz_http_helpers.error(self, 404, "not found")
            return
        etag, mime, data = asset
        cache = "private, no-cache"
        if name == "index.html":
            _, data = _entry_html(www_root)
            etag = _content_tag(data)
            cache = "private, max-age=86400"
        elif name in _ASSETS:
            # 只有与当前内容严格匹配的地址才可直接复用，旧地址和无版本地址仍需校验。
            query = urllib.parse.urlsplit(self.path).query
            if query == "v=" + etag[1:-1]:
                cache = "private, max-age=31536000, immutable"
        compress = (len(data) > 1024 and mime.startswith("text/")
                    and _accepts_gzip(self.headers.get("Accept-Encoding", "")))
        # 同一资源可能通过不同编码到达浏览器，使用弱验证器并按编码区分缓存。
        validator = "W/" + etag
        tags = {item.strip().removeprefix("W/") for item in self.headers.get("If-None-Match", "").split(",")}
        unchanged = etag in tags or "*" in tags
        self.send_response(304 if unchanged else 200)
        self.send_header("ETag", validator)
        self.send_header("Vary", "Accept-Encoding")
        self.send_header("Cache-Control", cache)
        self.send_header("X-Content-Type-Options", "nosniff")
        if name == "index.html":
            self.send_header("Content-Security-Policy", _entry_csp(data))
        if unchanged:
            self.end_headers()
            return
        if compress:
            data = _compressed_asset(data)
            self.send_header("Content-Encoding", "gzip")
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _drain_body(self):
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            self.close_connection = True
            return
        if length < 0 or length > _yz_core.MAX_BODY:
            self.close_connection = True
            return
        remaining = length
        while remaining > 0:
            chunk = self.rfile.read(min(65536, remaining))
            if not chunk:
                break
            remaining -= len(chunk)

    def do_POST(self):
        self._yz_responded = False  # 每次请求重置，供 _bad_request 判断是否已开始写响应
        path = self._path()
        if not path.startswith("/api/"):
            _yz_http_helpers.error(self, 404, "未知接口")
            return
        media_type = self.headers.get("Content-Type", "").split(";", 1)[0].strip().lower()
        # 早退前排空请求体，避免客户端未发完即 RST，以及 keep-alive 把残留 body 当新请求解析。
        if media_type != "application/json":
            # 早退直接关闭连接，避免为排空慢客户端请求体长期占用请求槽。
            self.close_connection = True
            _yz_http_helpers.error(self, 415, "请求必须使用 application/json")
            return
        sec_site = self.headers.get("Sec-Fetch-Site", "").strip().lower()
        if sec_site == "cross-site":
            self.close_connection = True
            _yz_http_helpers.error(self, 403, "拒绝跨站请求")
            return
        host_header = self.headers.get("Host", "")
        origin = self.headers.get("Origin", "").strip()
        if origin and not _origin_matches_host(origin, host_header):
            # fnOS 远程网关会把 Host 改写成客户端 IPv6，浏览器仍给出 same-origin，据此放行。
            if sec_site != "same-origin" or not _origin_syntax_ok(origin) or not _host_header_name(host_header):
                self.close_connection = True
                _yz_http_helpers.error(self, 403, "请求来源不被允许")
                return
        try:
            data = _yz_http_helpers.read_json(self)
        except Exception as exc:
            self.close_connection = True
            _yz_http_helpers.error(self, 400, "请求格式错误: %s" % exc)
            return
        uid = self._uid()
        if not _yz_core.valid_uid(uid):
            _yz_http_helpers.error(self, 401, "缺少有效的网关用户身份")
            return
        if not isinstance(data, dict):
            _yz_http_helpers.error(self, 400, "请求必须为对象")
            return
        if "id" in data and not isinstance(data["id"], str):
            _yz_http_helpers.error(self, 400, "无效的编号")
            return
        data["uid"] = int(uid)
        # 禁止客户端提供内部的身份、临时文件或重试标记。
        data = {k: v for k, v in data.items() if not k.startswith("_")}
        if path in ("/api/batch-precheck", "/api/batch-extract") and isinstance(data.get("paths"), list) and len(data["paths"]) > 200:
            _yz_http_helpers.error(self, 400, "单批最多 200 个外包，请分批提交")
            return
        try:
            if path not in ("/api/extract", "/api/test", "/api/archive", "/api/batch-extract"):
                return Handler._dispatch(self, path, data, uid)

            def _admitted(handler, p, clean_data, user):
                # 幂等重放/冲突不占名额，只有真正创建任务才走配额预占。
                paths = clean_data.get("paths")
                count = len(paths) if p == "/api/batch-extract" and isinstance(paths, list) else 1
                if not _reserve(user, count):
                    _yz_http_helpers.error(handler, 429, "账号最多同时提交 200 项，请等待部分任务完成后再试")
                    return
                try:
                    return Handler._dispatch(handler, p, clean_data, user)
                finally:
                    _release_admission(user, count)

            return _dispatch_create_post(self, path, data, uid, _admitted)
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True
        except Exception as exc:
            self.close_connection = True
            _yz_http_helpers.log("POST 请求未处理异常 %s: %s" % (path, exc))
            if not getattr(self, "_yz_responded", False):
                try:
                    _yz_http_helpers.error(self, 500, "服务器内部错误")
                except OSError:
                    pass

    def _dispatch(self, path, data, uid):
        if isinstance(data.get("password"), dict):
            ref = data["password"].get("vaultId")
            item = next((it for it in _yz_vault.vault_list(uid) if it.get("id") == ref and ref), None)
            if not item:
                _yz_http_helpers.error(self, 400, "密码条目已失效，请重新选择")
                return
            if _yz_vault.vault_entry_is_bad(uid, item.get("id")):
                _yz_http_helpers.error(self, 400, "该密码条目已损坏，请在密码库中重新编辑保存或删除后重输密码")
                return
            data["password"] = item["password"]
            if not data.get("passwordEncoding"):
                data["passwordEncoding"] = _yz_vault.vault_entry_encoding(item)
        if path in ("/api/extract", "/api/preview"):
            try:
                _yz_listing._resolve_selection(data, uid)
            except (TypeError, KeyError, ValueError) as exc:
                _yz_http_helpers.error(self, 400, str(exc))
                return
            except Exception as exc:
                _fail_fixed(self, 400, exc)
                return

        handler = _POST_ROUTES.get(path)
        if handler is not None:
            return handler(self, data, uid)

        routes = {"/api/extract": _yz_extract.do_extract, "/api/archive": _yz_archive.do_archive, "/api/test": _yz_extract.do_test_archive}
        fn = routes.get(path)
        if not fn:
            _yz_http_helpers.error(self, 404, "未知接口")
            return
        jid = _yz_jobs.new_job(path.rsplit("/", 1)[-1], data.get("title") or "", uid, data)
        if path == "/api/extract":
            with _yz_core.JOBS_LOCK:
                _yz_core.JOBS[jid]["_settings_snapshot"] = _yz_settings.get_settings(uid)
        _yz_jobs.submit_job(jid, fn, data)
        _yz_http_helpers.json_response(self, 202, {"ok": True, "id": jid})

def _origin_syntax_ok(origin):
    try:
        parsed = urllib.parse.urlsplit(origin)
        parsed.port
    except ValueError:
        return False
    return parsed.scheme in ("http", "https") and bool(parsed.hostname)


def _valid_port_suffix(text):
    return bool(text) and len(text) <= 5 and text.isascii() and text.isdigit() and int(text) <= 65535


def _host_header_name(host_header):
    h = (host_header or "").strip().lower()
    if not h:
        return None
    if h.startswith("["):
        end = h.find("]")
        if end <= 1:
            return None
        rest = h[end + 1:]
        if rest and (not rest.startswith(":") or not _valid_port_suffix(rest[1:])):
            return None
        return h[1:end]
    name, sep, port = h.partition(":")
    if not name or (sep and not _valid_port_suffix(port)):
        return None
    return name


def _origin_matches_host(origin, host_header):
    # 端口只做语法校验不比对数值（远程访问端口随机），主机名去尾点后比较。
    if not _origin_syntax_ok(origin):
        return False
    parsed = urllib.parse.urlsplit(origin)
    hhost = _host_header_name(host_header)
    if not hhost:
        return False
    return parsed.hostname.lower().rstrip(".") == hhost.rstrip(".")


class UnixServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True
    request_queue_size = 128

    def process_request(self, request, client_address):
        if not _REQUEST_SLOTS.acquire(blocking=False):
            # 槽位耗尽时明确返回 503，而不是无响应直接断开连接。
            body = '{"ok":false,"error":"服务繁忙，请稍后重试"}'.encode("utf-8")
            try:
                request.settimeout(2)
                request.sendall(
                    b"HTTP/1.1 503 Service Unavailable\r\nContent-Type: application/json\r\n"
                    b"Connection: close\r\nContent-Length: " + str(len(body)).encode() +
                    b"\r\n\r\n" + body)
            except OSError:
                pass
            finally:
                try:
                    request.close()
                except OSError:
                    pass
            return
        try:
            super().process_request(request, client_address)
        except Exception:
            _REQUEST_SLOTS.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            _REQUEST_SLOTS.release()
    allow_reuse_address = True

# 启动时清理上次崩溃遗留的临时文件，只扫本应用前缀。
STALE_TEMP_SECONDS = 3600
# 保留旧前缀清扫（新版不再生成，但旧版本残留仍需清理）。
_STALE_TEMP_PREFIXES = ("YuZip-split-", "YuZip-tar-", "YuZip-sfx-", ".YuZip-stream-",
                        ".YuZip-bak-", ".YuZip-over-", ".YuZip-aes-")
# 恢复备份（.yuzip-restore-）由 recovery/ 索引独立管理，绝不纳入自动删除前缀。
_RESTORE_PROTECT_PREFIXES = (".yuzip-restore-",)
# journal 只允许记录应用自建临时前缀，防御日志被篡改后借清理流程删除任意目录。
_JOURNAL_TEMP_PREFIXES = _STALE_TEMP_PREFIXES + (
    "YuZip-members-", ".yuzip-stage-",
)


def _allowed_temp_roots():
    roots = [tempfile.gettempdir(), "/tmp", "/var/tmp", os.environ.get("TRIM_PKGVAR") or ""]
    out = set()
    for root in roots:
        if root and os.path.isdir(root):
            out.add(os.path.realpath(root))
    return out


def _in_allowed_temp_area(real, parent_real):
    """realpath 须位于允许的临时根或卷内子目录（不能是根/卷根本身，也不能经 .. 逃出父目录）。"""
    if not real or not parent_real or real == parent_real:
        return False
    try:
        if os.path.commonpath((real, parent_real)) != parent_real:
            return False
        for root in _allowed_temp_roots():
            if os.path.commonpath((real, root)) == root and real != root:
                return True
    except ValueError:
        return False
    return bool(_yz_config.VOL_RE.match(real) and not _yz_config.VOL_ROOT_RE.match(real)
                and _yz_config.VOL_RE.match(parent_real)
                and not _yz_config.VOL_ROOT_RE.match(parent_real))


def _journal_path_shape_ok(path):
    """静态校验绝对路径、白名单前缀与允许目录（不含 lstat/属主，供区分策略剔除与暂时不可 stat）。"""
    if not path or not os.path.isabs(path):
        return False
    stripped = path.rstrip(os.sep)
    base = os.path.basename(stripped)
    if not base or not any(base.startswith(p) for p in _JOURNAL_TEMP_PREFIXES):
        return False
    if base.startswith(_RESTORE_PROTECT_PREFIXES):
        return False
    parent_real = os.path.realpath(os.path.dirname(stripped) or "/")
    real = os.path.realpath(path)
    return (real == os.path.join(parent_real, base)
            and _in_allowed_temp_area(real, parent_real))


def _journal_target_ok(path):
    """仅允许临时根或卷内目录下、本人所有且非软链的白名单前缀临时产物；返回 lstat 或 None。"""
    if not _journal_path_shape_ok(path):
        return None
    try:
        st = os.lstat(path)
    except OSError:
        return None
    if stat.S_ISLNK(st.st_mode) or st.st_uid != os.geteuid():
        return None
    return st


def _rewrite_journal_lines(lines):
    directory = os.path.dirname(_yz_vault.TEMP_JOURNAL)
    if directory:
        os.makedirs(directory, mode=0o700, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".YuZip-journal-", dir=directory or None)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.writelines(lines)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, _yz_vault.TEMP_JOURNAL)
    finally:
        if os.path.exists(tmp):
            try:
                os.unlink(tmp)
            except OSError:
                pass


def _active_job_temp_paths():
    """收集运行中任务登记过的暂存/合并路径，防止运行期清扫误删长耗时任务。"""
    out = set()
    with _yz_core.JOBS_LOCK:
        for job in _yz_core.JOBS.values():
            if job.get("done"):
                continue
            for key in ("_stage_dir", "_batch_stage_dir", "_smart_merged_path", "_writing"):
                path = job.get(key)
                if isinstance(path, str) and path:
                    out.add(path)
            for path in job.get("tempfiles") or ():
                if isinstance(path, str) and path:
                    out.add(path)
    return out


def sweep_stale_tempfiles(protect_active=False):
    """删除上次异常退出遗留且超时的临时归档/暂存目录；运行期调用时跳过活跃任务路径。"""
    cutoff = time.time() - STALE_TEMP_SECONDS
    active = _active_job_temp_paths() if protect_active else set()
    tmpdir = tempfile.gettempdir()
    for prefix in _STALE_TEMP_PREFIXES:
        for path in glob.glob(os.path.join(tmpdir, prefix + "*")):
            if path in active:
                continue
            try:
                st = os.lstat(path)
                if stat.S_ISLNK(st.st_mode) or st.st_uid != os.geteuid() or st.st_mtime >= cutoff:
                    continue
                if stat.S_ISDIR(st.st_mode):
                    shutil.rmtree(path, ignore_errors=True)
                else:
                    os.unlink(path)
            except OSError:
                pass
    _sweep_journal(cutoff, active)


def _sweep_journal(cutoff, active=None):
    """处理日志里的临时产物；严格校验前缀白名单、非软链、属主和临时根目录后再删。"""
    active = active or set()
    try:
        if stat.S_ISLNK(os.lstat(_yz_vault.TEMP_JOURNAL).st_mode):
            return
        with _yz_vault._TEMP_JOURNAL_LOCK, open(_yz_vault.TEMP_JOURNAL, "r", encoding="utf-8") as fh:
            lines = fh.readlines()
    except OSError:
        return
    removed = set()
    for line in lines:
        path = line.rstrip("\n")
        if not path or path in active:
            continue
        st = _journal_target_ok(path)
        if st is None:
            # 文件仍在且静态白名单通过（如暂时 lstat 失败）时保留记录供下轮清扫；
            # 非白名单/软链/越界记录只从日志剔除，已不存在的死记录直接丢弃。
            if os.path.lexists(path) and _journal_path_shape_ok(path):
                continue
            removed.add(path)
            continue
        if st.st_mtime >= cutoff:
            continue
        try:
            if stat.S_ISDIR(st.st_mode):
                shutil.rmtree(path, ignore_errors=True)
            else:
                os.unlink(path)
        except OSError:
            pass
        if not os.path.lexists(path):
            removed.add(path)
    if removed:
        # 锁内重读最新日志，只剔除本次确认已删的路径，保留清扫期间新追加的记录。
        try:
            with _yz_vault._TEMP_JOURNAL_LOCK:
                with open(_yz_vault.TEMP_JOURNAL, "r", encoding="utf-8") as fh:
                    latest = fh.readlines()
                kept = [line for line in latest if line.rstrip("\n") not in removed]
                if kept != latest:
                    _rewrite_journal_lines(kept)
        except OSError as exc:
            _yz_http_helpers.log("重写临时文件日志失败: %s" % exc)

def _terminate_job_procs():
    """停机时终结仍在运行的 7z 子进程，避免遗留孤儿进程继续写盘。"""
    with _yz_core.JOBS_LOCK:
        procs = []
        for job in _yz_core.JOBS.values():
            procs.extend(p for p in (job.get("procs") or []) if p)
            if job.get("proc"):
                procs.append(job["proc"])
    _yz_core.stop_procs(procs, timeout=3)

def main():
    if not os.path.isfile(_yz_config.SEVENZ):
        _yz_http_helpers.log("ERROR: 7zzs not found at %s" % _yz_config.SEVENZ)
        sys.exit(1)
    # 开发开关会跳过 ACL 并注入默认 uid，必须在启动日志里显眼提示，防止误入生产。
    if _yz_acl._dev_no_acl():
        _yz_http_helpers.log("WARNING: YUZIP_DEV_NO_ACL 已开启且无 TRIM_API_TOKEN —— ACL 已禁用、请求将使用默认 uid，切勿用于生产")
    sock_dir = os.path.dirname(_yz_config.SOCKET_PATH)
    os.makedirs(sock_dir, exist_ok=True, mode=0o700)
    # 单实例锁：防止重复启动时第二个进程删掉正在运行实例的 Unix socket 文件。
    lock_fd = os.open(_yz_config.SOCKET_PATH + ".lock", os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(lock_fd)
        _yz_http_helpers.log("ERROR: another yuzip server is already running")
        sys.exit(1)
    # 取得单实例锁后再清理残留临时文件，避免重复启动误删运行中实例的临时产物。
    sweep_stale_tempfiles()
    if os.path.lexists(_yz_config.SOCKET_PATH):
        # 只清理真正的 socket 文件，避免跟随/误删预置的普通文件或符号链接。
        if not stat.S_ISSOCK(os.lstat(_yz_config.SOCKET_PATH).st_mode):
            os.close(lock_fd)
            _yz_http_helpers.log("ERROR: socket path is occupied by a non-socket file")
            sys.exit(1)
        os.unlink(_yz_config.SOCKET_PATH)
    # 收紧 umask 并在恢复任务前立即 chmod，消除 bind 到 chmod 之间的 0755 窗口；禁掉 other 位。
    socket_mode = _yz_config.SOCKET_MODE & 0o770
    old_umask = os.umask(0o077)
    try:
        server = UnixServer(_yz_config.SOCKET_PATH, Handler)
        os.chmod(_yz_config.SOCKET_PATH, socket_mode)
    finally:
        os.umask(old_umask)
    _yz_jobs._restore_interrupted()
    _yz_jobs.start_activity_writer()
    threading.Thread(target=_yz_jobs._history_maintenance, daemon=True).start()
    _yz_http_helpers.log("serving %s on %s (www=%s, socket mode=%o)" % (_yz_config.GATEWAY_PREFIX, _yz_config.SOCKET_PATH, _yz_config.WWW_DIR, socket_mode))
    # SIGTERM 转 KeyboardInterrupt 走优雅退出，给任务几秒收尾。
    def _on_sigterm(signum, frame):
        raise KeyboardInterrupt
    signal.signal(signal.SIGTERM, _on_sigterm)
    try:
        downloads.start_downloads()
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        _yz_jobs.stop_activity_writer()
        downloads.stop_downloads()
        _yz_jobs._checkpoint()
        _yz_vault._flush_vault_hits()
        _terminate_job_procs()
        server.server_close()
        if os.path.exists(_yz_config.SOCKET_PATH):
            os.unlink(_yz_config.SOCKET_PATH)
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
        except OSError:
            pass
        os.close(lock_fd)
