#!/usr/bin/env python3
# —— HTTP 安全/身份/归属/重试并发独立回归测试：纯标准库 + 真实 Unix socket，不依赖 7z 或外部网关 ——

import atexit
import collections
import http.client
import json
import os
import shutil
import socket
import stat
import sys
import tempfile
import threading
import time
import types

sys.dont_write_bytecode = True
os.environ["PYTHONDONTWRITEBYTECODE"] = "1"

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SRC_DIR = os.path.join(REPO_ROOT, "src")
TMP_ROOT = tempfile.mkdtemp(prefix="yuzip-http-sec-")
APPDEST = os.path.join(TMP_ROOT, "appdest")
PKGVAR = os.path.join(TMP_ROOT, "pkgvar")
os.makedirs(APPDEST, mode=0o700)
os.makedirs(PKGVAR, mode=0o700)

for _key, _val in (
    ("TRIM_APPDEST", APPDEST),
    ("TRIM_PKGVAR", PKGVAR),
    ("YUZIP_VAULT", os.path.join(PKGVAR, "passwords.json")),
    ("YUZIP_TEMP_JOURNAL", os.path.join(PKGVAR, "tempfiles.journal")),
    ("YUZIP_PARALLEL_FILE", os.path.join(PKGVAR, "parallel.json")),
    ("YUZIP_DEV_NO_ACL", "0"),
):
    os.environ[_key] = _val
for _key in ("TRIM_API_TOKEN", "YUZIP_ADMIN_UIDS", "YUZIP_PARALLEL_ADMINS", "YUZIP_TRUST_ISADMIN_HEADER"):
    os.environ.pop(_key, None)
sys.path.insert(0, SRC_DIR)


def _cleanup_tmp():
    shutil.rmtree(TMP_ROOT, ignore_errors=True)


atexit.register(_cleanup_tmp)

from yuzip_server import (acl, core, extract, http_server, jobs, listing,  # noqa: E402
                         pathutil, vault)

SOCK_PATH = os.path.join(TMP_ROOT, "http.sock")
os.chmod(PKGVAR, 0o700)


class UnixHTTPConnection(http.client.HTTPConnection):
    def __init__(self, sock_path):
        super().__init__("localhost")
        self._sock_path = sock_path

    def connect(self):
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(20)
        sock.connect(self._sock_path)
        self.sock = sock


def req(method, target, body=None, uid="1000", ctype="application/json", extra=None):
    headers = {}
    if uid is not None:
        headers["X-Trim-Userid"] = uid
    if extra:
        headers.update(extra)
    payload = None
    if method == "POST":
        payload = json.dumps(body if body is not None else {}).encode("utf-8")
        if ctype is not None:
            headers["Content-Type"] = ctype
    conn = UnixHTTPConnection(SOCK_PATH)
    try:
        conn.request(method, target, body=payload, headers=headers)
        resp = conn.getresponse()
        raw = resp.read().decode("utf-8", "replace")
        return resp.status, raw
    finally:
        conn.close()


def jreq(*args, **kwargs):
    status, raw = req(*args, **kwargs)
    return status, json.loads(raw), raw


def make_fake_job(jid, owner="1000", **extra):
    job = {
        "id": jid, "kind": "/api/extract", "title": "测试任务", "done": True, "ok": False,
        "progress": 100, "stage": "", "log": collections.deque(["私密日志 secret-log-xyz"], maxlen=300),
        "error": "需要密码", "result": None, "proc": None, "procs": [], "cancelled": False,
        "queued": False, "started": time.time(), "finished": time.time(), "uid": owner,
        "needPassword": True, "needConfirm": False, "params": {"path": "/vol1/a.7z"},
    }
    job.update(extra)
    with core.JOBS_LOCK:
        core.JOBS[jid] = job
    return job


def cleanup_jobs(*jids):
    with core.JOBS_LOCK:
        for jid in jids:
            core.JOBS.pop(jid, None)


def test_auth_identity_and_ownership():
    # 直连 socket 但无网关身份头（且未开开发旁路）时一律 401；/api/ping 探活不要求身份。
    status, _, _ = jreq("GET", "/api/ping", uid=None)
    assert status == 200, status
    status, body, _ = jreq("GET", "/api/job?id=nonexistent", uid=None)
    assert status == 401, (status, body)
    status, body, _ = jreq("POST", "/api/browse", body={"path": "/vol1"}, uid=None)
    assert status == 401, (status, body)
    # 超长（21 位）或非数字 uid 均 401。
    for bad_uid in ("1" * 21, "12a", "-1"):
        status, _, _ = jreq("GET", "/api/job?id=x", uid=bad_uid)
        assert status == 401, (bad_uid, status)

    other_job = "otherjob001"
    own_job = "ownjob000001"
    lead_job = "leadzero0001"
    make_fake_job(other_job, owner="999", result={"out": "SECRET_RESULT"})
    make_fake_job(own_job, owner="123")
    make_fake_job(lead_job, owner="123")
    try:
        # 他人 job 的查询/日志一律 404，且不泄露日志内容。
        status, body, _ = jreq("GET", "/api/job?id=%s" % other_job, uid="1000")
        assert status == 404, (status, body)
        status, body, _ = jreq("GET", "/api/job/log?id=%s" % other_job, uid="1000")
        assert status == 404 and "secret-log-xyz" not in str(body), (status, body)
        status, body, _ = jreq("GET", "/api/job/log?id=%s" % own_job, uid="00123")
        assert status == 200 and "secret-log-xyz" in str(body), (status, body)
        # leading-zero uid 规范化为十进制字符串后与归属一致。
        status, data, _ = jreq("GET", "/api/job?id=%s" % lead_job, uid="00123")
        assert status == 200 and data["job"]["id"] == lead_job, (status, data)
        status, _, _ = jreq("GET", "/api/job?id=%s" % other_job, uid="00123")
        assert status == 404, status
    finally:
        cleanup_jobs(other_job, own_job, lead_job)


def test_g5_content_type_and_cross_site():
    # 非 application/json 在进入路由前直接 415，即使 body 不是合法 JSON。
    status, body, _ = jreq("POST", "/api/vault", body={"action": "list"}, ctype="text/plain")
    assert status == 415 and "application/json" in body["error"], (status, body)
    # 手工发送非 JSON 原始字节 + text/plain，确认是 415 而不是 400。
    headers = {"X-Trim-Userid": "1000", "Content-Type": "text/plain"}
    conn = UnixHTTPConnection(SOCK_PATH)
    try:
        conn.request("POST", "/api/browse", body=b"plain text", headers=headers)
        resp = conn.getresponse()
        assert resp.status == 415, resp.status
        resp.read()
    finally:
        conn.close()
    # 带 charset 参数的小写/混合大小写 media type 可正常进入业务。
    status, body, _ = jreq("POST", "/api/cancel-precheck", body={"id": "pc-none"},
                          ctype="Application/JSON; charset=UTF-8")
    assert status == 200 and body["ok"] is True, (status, body)

    # cross-site 一律 403。
    status, body, _ = jreq("POST", "/api/cancel-precheck", body={"id": "x"},
                          extra={"Sec-Fetch-Site": "cross-site"})
    assert status == 403, (status, body)
    # 无 Sec-Fetch-Site 但 Origin 与 Host 不一致 -> 403；一致 -> 放行。
    status, body, _ = jreq("POST", "/api/cancel-precheck", body={"id": "x"},
                          extra={"Origin": "http://evil.example.com", "Host": "nas.local"})
    assert status == 403, (status, body)
    status, body, _ = jreq("POST", "/api/cancel-precheck", body={"id": "x"},
                          extra={"Origin": "http://NAS.local:80", "Host": "nas.local"})
    assert status == 200, (status, body)
    # fnOS 远程中继/Nginx $host 去端口转发：Origin 与 Host 端口不同但主机名一致时放行。
    for origin, host in (
        ("https://office.example.com:33085", "office.example.com"),
        ("https://office.example.com:33085", "office.example.com:5666"),
        ("https://office.example.com", "office.example.com:33085"),
        ("https://OFFICE.example.com:41559", "office.example.com"),
        ("http://[::1]:33085", "[::1]:5666"),
    ):
        status, body, raw = jreq("POST", "/api/cancel-precheck", body={"id": "x"},
                                 extra={"Origin": origin, "Host": host})
        assert status == 200, (origin, host, status, raw)
    # 主机名不同、Origin 非 http(s)/解析失败仍拒绝。
    status, body, _ = jreq("POST", "/api/cancel-precheck", body={"id": "x"},
                           extra={"Origin": "https://evil.example.com:33085", "Host": "office.example.com"})
    assert status == 403, (status, body)
    for bad_origin, bad_host in (("ftp://office.example.com:21", "office.example.com"),
                                 ("null", "office.example.com"),
                                 ("https://office.example.com:bad", "office.example.com"),
                                 ("https://office.example.com:70000", "office.example.com"),
                                 ("https://office.example.com:33085", "")):
        status, body, _ = jreq("POST", "/api/cancel-precheck", body={"id": "x"},
                               extra={"Origin": bad_origin, "Host": bad_host})
        assert status == 403, (bad_origin, bad_host, status, body)
    # 相同主机名但 Sec-Fetch-Site: cross-site 仍 403。
    status, body, _ = jreq("POST", "/api/cancel-precheck", body={"id": "x"},
                           extra={"Origin": "https://office.example.com:33085",
                                  "Host": "office.example.com", "Sec-Fetch-Site": "cross-site"})
    assert status == 403, (status, body)
    # fnOS 远程网关把 Host 改写成客户端 IPv6：仅浏览器给出 same-origin 时放行，否则拒绝。
    status, body, _ = jreq("POST", "/api/cancel-precheck", body={"id": "x"},
                           extra={"Origin": "https://office.example.com:43797",
                                  "Host": "[2409:db8::1]", "Sec-Fetch-Site": "same-origin"})
    assert status == 200, (status, body)
    for site in ("", "same-site", "none", "cross-site"):
        extra = {"Origin": "https://office.example.com:43797", "Host": "[2409:db8::1]"}
        if site:
            extra["Sec-Fetch-Site"] = site
        status, body, _ = jreq("POST", "/api/cancel-precheck", body={"id": "x"}, extra=extra)
        assert status == 403, (site, status, body)
    # 畸形 Origin 即使伪造 same-origin 也不能绕过校验。
    for bad_origin in ("https://office.example.com:bad", "https://office.example.com:70000"):
        status, body, _ = jreq("POST", "/api/cancel-precheck", body={"id": "x"},
                               extra={"Origin": bad_origin, "Host": "[2409:db8::1]",
                                      "Sec-Fetch-Site": "same-origin"})
        assert status == 403, (bad_origin, status, body)
    # 无 Origin、无 Sec-Fetch-Site 的 curl 同源/本地工具调用不误拒。
    status, body, _ = jreq("POST", "/api/cancel-precheck", body={"id": "x"})
    assert status == 200, (status, body)

    # 超限 Content-Length 未读体时必须回 400 并关闭连接，不能残留在 keep-alive 连接里。
    for raw_len in (str(core.MAX_BODY + 1), "-1"):
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
            s.settimeout(5)
            s.connect(SOCK_PATH)
            head = ("POST /api/cancel-precheck HTTP/1.1\r\nHost: nas.local\r\n"
                    "Content-Type: application/json\r\nX-Trim-Userid: 1000\r\n"
                    "Content-Length: %s\r\n\r\n" % raw_len).encode("ascii")
            try:
                s.sendall(head + b"abc")
            except (BrokenPipeError, ConnectionResetError):
                # 服务端判定超限后立即关闭连接，客户端可能来不及写完请求体。
                pass
            raw = b""
            while True:
                chunk = s.recv(65536)
                if not chunk:
                    break
                raw += chunk
        assert b" 400 " in raw and b"content-length" in raw.lower(), raw


def test_uncovered_routes_and_params():
    # action: true（JSON true 解析为 bool）在 /api/job-password 被拒为 400。
    status, body, _ = jreq("POST", "/api/job-password", body={"id": "whatever", "action": True})
    assert status == 400 and body["error"] == "无效的 action", (status, body)
    # 非字符串 id 在公共入口统一 400。
    status, body, _ = jreq("POST", "/api/prioritize", body={"id": True})
    assert status == 400, (status, body)

    # /api/browse：参数错误 ValueError 透传 400，业务正常时透传规范化 uid。
    status, body, _ = jreq("POST", "/api/browse", body={"path": "/etc"})
    assert status == 400, (status, body)
    seen = {}

    def fake_browse(path, uid, **kwargs):
        seen["uid"] = uid
        return {"dirs": []}

    orig_browse = pathutil.browse_dirs
    pathutil.browse_dirs = fake_browse
    try:
        status, body, _ = jreq("POST", "/api/browse", body={"path": ""}, uid="00123")
        assert status == 200 and body["ok"] is True and seen["uid"] == "123", (status, body)
    finally:
        pathutil.browse_dirs = orig_browse

    # /api/list-page：非 /volN 路径 400；monkeypatch 业务后确认归属 uid 透传。
    status, body, _ = jreq("POST", "/api/list-page", body={"path": "/etc/passwd"})
    assert status == 400, (status, body)
    orig_safe = pathutil.safe_path
    orig_page = listing.list_page
    orig_denied = acl.acl_denied
    pathutil.safe_path = lambda p, must_exist=True: p
    acl.acl_denied = lambda p, uid, *a, **kw: False
    listing.list_page = lambda data, uid: {"items": [], "seenUid": uid}
    try:
        status, body, _ = jreq("POST", "/api/list-page", body={"path": "/vol1/x.zip"}, uid="00123")
        assert status == 200 and body["seenUid"] == "123", (status, body)
    finally:
        pathutil.safe_path = orig_safe
        listing.list_page = orig_page
        acl.acl_denied = orig_denied

    # /api/cancel-precheck：只能取消本人 (uid, id) 预检事件。
    own_ev, other_ev = threading.Event(), threading.Event()
    with http_server._precheck_lock:
        http_server._prechecks[("1000", "pc-1")] = own_ev
        http_server._prechecks[("999", "pc-1")] = other_ev
    try:
        status, body, _ = jreq("POST", "/api/cancel-precheck", body={"id": "pc-1"}, uid="1000")
        assert status == 200 and own_ev.is_set() and not other_ev.is_set(), (status, body)
        status, body, _ = jreq("POST", "/api/cancel-precheck", body={"id": "pc-1"}, uid="1001")
        assert status == 200 and not other_ev.is_set(), (status, body)
    finally:
        with http_server._precheck_lock:
            http_server._prechecks.pop(("1000", "pc-1"), None)
            http_server._prechecks.pop(("999", "pc-1"), None)

    # /api/prioritize：他人任务不移动队列（moved=False），本人排队任务正常提前。
    other_job, own_job = "queueother01", "queueown00001"
    make_fake_job(other_job, owner="999", done=False, queued=True, needPassword=False)
    make_fake_job(own_job, owner="1000", done=False, queued=True, needPassword=False)
    saved_queue = list(core._JOB_QUEUE)
    try:
        with core.PARALLEL_LOCK:
            core._JOB_QUEUE.clear()
            core._JOB_QUEUE.extend([(other_job, {}), (own_job, {})])
        status, body, _ = jreq("POST", "/api/prioritize", body={"id": other_job}, uid="1000")
        assert status == 200 and body["moved"] is False, (status, body)
        assert list(core._JOB_QUEUE)[0][0] == other_job
        status, body, _ = jreq("POST", "/api/prioritize", body={"id": own_job}, uid="1000")
        assert status == 200 and body["moved"] is True, (status, body)
        assert list(core._JOB_QUEUE)[0][0] == own_job
    finally:
        with core.PARALLEL_LOCK:
            core._JOB_QUEUE.clear()
            core._JOB_QUEUE.extend(saved_queue)
        cleanup_jobs(other_job, own_job)


def test_internal_error_no_path_leak():
    secret_path = os.path.join(TMP_ROOT, "super-secret-keydir", "passwords.json.key")
    orig_get = http_server._get_owned_job
    http_server._get_owned_job = lambda jid, uid: (_ for _ in ()).throw(
        OSError("[Errno 13] Permission denied: '%s'" % secret_path))
    try:
        status, body, raw = jreq("POST", "/api/job-password",
                                 body={"id": "j1", "action": "ok", "password": "x"})
        assert status == 500 and body["ok"] is False, (status, body)
        assert secret_path not in raw and "passwords.json" not in raw, raw
    finally:
        http_server._get_owned_job = orig_get

    orig_list = vault.vault_list
    vault.vault_list = lambda uid: (_ for _ in ()).throw(
        RuntimeError("corrupt key at %s" % secret_path))
    try:
        status, body, raw = jreq("POST", "/api/vault", body={"action": "list"})
        assert status == 500 and secret_path not in raw and ".key" not in body["error"], (status, raw)
    finally:
        vault.vault_list = orig_list


def test_s1_admin_header_boundary():
    def fake_h(uid, isadmin=None):
        h = {}
        if uid is not None:
            h["X-Trim-Userid"] = uid
        if isadmin is not None:
            h["X-Trim-Isadmin"] = isadmin
        return types.SimpleNamespace(headers=h)

    assert http_server._request_is_admin(fake_h("1234", "true")) is True
    assert http_server._request_is_admin(fake_h("0")) is True
    assert http_server._request_is_admin(fake_h("1234")) is False

    # 显式收紧 YUZIP_TRUST_ISADMIN_HEADER=0：伪造网关头不再生效，但 uid 0 与本地白名单仍认可。
    os.environ["YUZIP_TRUST_ISADMIN_HEADER"] = "0"
    os.environ["YUZIP_PARALLEL_ADMINS"] = "0042"
    os.environ["YUZIP_ADMIN_UIDS"] = "77"
    try:
        assert http_server._request_is_admin(fake_h("1234", "true")) is False
        assert http_server._request_is_admin(fake_h("0", "false")) is True
        assert http_server._request_is_admin(fake_h("42", "false")) is True
        assert http_server._request_is_admin(fake_h("77")) is True
        assert http_server._can_set_parallel("77") is True
    finally:
        os.environ.pop("YUZIP_TRUST_ISADMIN_HEADER", None)
        os.environ.pop("YUZIP_PARALLEL_ADMINS", None)
        os.environ.pop("YUZIP_ADMIN_UIDS", None)


def test_sync_quota_429_and_timeout_503():
    entered = threading.Event()
    release = threading.Event()
    counter_lock = threading.Lock()
    active = [0]
    orig_precheck = extract.precheck_batch
    orig_probe = extract.probe_archive

    def fake_precheck(paths, **kwargs):
        with counter_lock:
            active[0] += 1
            if active[0] == http_server._SYNC_UID_MAX:
                entered.set()
        try:
            release.wait(10)
            return {"results": []}
        finally:
            with counter_lock:
                active[0] -= 1

    extract.precheck_batch = fake_precheck
    extract.probe_archive = lambda path, uid: {"name": "a.7z"}
    results = []

    def worker(i):
        st, body, _ = jreq("POST", "/api/batch-precheck",
                           body={"id": "pc-q-%d" % i, "paths": ["/vol1/a.7z"]}, uid="1000")
        results.append((st, body))

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(http_server._SYNC_UID_MAX)]
    try:
        for t in threads:
            t.start()
        assert entered.wait(5), "并发预检未按预期进入配额槽位"
        # 同 uid 第 5 个同步请求（batch-precheck 或 probe）立即 429。
        st, body, _ = jreq("POST", "/api/batch-precheck",
                           body={"paths": ["/vol1/a.7z"]}, uid="1000")
        assert st == 429, (st, body)
        st, body, _ = jreq("POST", "/api/probe", body={"path": "/vol1/a.7z"}, uid="1000")
        assert st == 429, (st, body)
        # 其它 uid 不受该账号配额挤占。
        st, body, _ = jreq("POST", "/api/probe", body={"path": "/vol1/a.7z"}, uid="1001")
        assert st == 200 and body["ok"] is True, (st, body)
        release.set()
        for t in threads:
            t.join(10)
        assert [r[0] for r in results] == [200] * http_server._SYNC_UID_MAX, results
        assert not http_server._sync_uid_counts, dict(http_server._sync_uid_counts)
    finally:
        release.set()
        extract.precheck_batch = orig_precheck
        extract.probe_archive = orig_probe

    # 全局 sync_slot 获取超时 TimeoutError -> 明确 503 中文提示而非笼统 500。
    import contextlib

    @contextlib.contextmanager
    def timeout_slot(*args, **kwargs):
        raise jobs.SyncSlotBusyError("slot acquire timeout")
        yield

    orig_slot = jobs.sync_slot
    jobs.sync_slot = timeout_slot
    try:
        st, body, _ = jreq("POST", "/api/probe", body={"path": "/vol1/a.7z"}, uid="1002")
        assert st == 503 and "服务繁忙" in body["error"], (st, body)
        st, body, _ = jreq("POST", "/api/list", body={"path": "/vol1/a.7z"}, uid="1002")
        assert st == 503 and "服务繁忙" in body["error"], (st, body)
        # 批量预检遇到同步槽排队超时必须整批回 503，不能把健康包标成预检失败。
        st, body, _ = jreq("POST", "/api/batch-precheck", body={"paths": ["/vol1/a.7z"]}, uid="1002")
        assert st == 503 and "服务繁忙" in body["error"], (st, body)
    finally:
        jobs.sync_slot = orig_slot


def test_g2_concurrent_retry_claim():
    jid = "retryclaim0001"
    job = make_fake_job(jid, owner="1000", kind="/api/extract")
    submitted = []
    sub_lock = threading.Lock()
    release_submit = threading.Event()
    submit_entered = threading.Event()
    orig_submit = jobs.submit_job
    orig_seal = jobs._seal_job_params
    # 测试环境无自研 AES 原生库，跳过任务参数密码封存，专注验证重试认领并发语义。
    jobs._seal_job_params = lambda params: dict(params) if params else params

    def fake_submit(new_id, fn, params):
        with sub_lock:
            submitted.append(new_id)
            submit_entered.set()
        # 阻塞在途提交，让并发的另一接口必在占位检查阶段被拒（409）。
        release_submit.wait(5)
        with core.JOBS_LOCK:
            if new_id in core.JOBS:
                core.JOBS[new_id]["queued"] = False

    jobs.submit_job = fake_submit
    outcomes = []
    barrier = threading.Barrier(2)

    def call_a():
        barrier.wait(5)
        outcomes.append(jreq("POST", "/api/job-retry", body={"id": jid, "password": "pw"})[0])

    def call_b():
        barrier.wait(5)
        outcomes.append(jreq("POST", "/api/retry-password", body={"id": jid, "password": "pw2"})[0])

    ta, tb = threading.Thread(target=call_a), threading.Thread(target=call_b)
    try:
        ta.start()
        tb.start()
        assert submit_entered.wait(5), "重提任务未进入提交阶段"
        deadline = time.time() + 3
        while len(outcomes) < 1 and time.time() < deadline:
            time.sleep(0.02)
        assert outcomes == [409], outcomes
        release_submit.set()
        ta.join(10)
        tb.join(10)
        assert sorted(outcomes) == [200, 409], outcomes
        assert len(submitted) == 1, submitted
        assert jid not in core.JOBS or core.JOBS.get(jid) is None
    finally:
        release_submit.set()
        jobs.submit_job = orig_submit
        jobs._seal_job_params = orig_seal
        new_ids = [x for x in submitted if x != jid]
        cleanup_jobs(jid, *new_ids)

    # 提交异常回滚后必须清除两个占位标志，允许后续再次重试。
    jid2 = "retryrollback1"
    job2 = make_fake_job(jid2, owner="1000", kind="/api/extract")
    calls = [0]

    def flaky_submit(new_id, fn, params):
        calls[0] += 1
        if calls[0] == 1:
            raise OSError("disk full /internal/path")

    jobs.submit_job = flaky_submit
    jobs._seal_job_params = lambda params: dict(params) if params else params
    try:
        st, _, _ = jreq("POST", "/api/retry-password", body={"id": jid2, "password": "pw"})
        assert st == 500 and calls[0] == 1, (st, calls)
        assert not job2.get("_retrying") and not job2.get("passwordRetried"), job2
        st, _, _ = jreq("POST", "/api/job-retry", body={"id": jid2, "password": "pw"})
        assert st == 200 and calls[0] == 2, (st, calls)
    finally:
        jobs.submit_job = orig_submit
        jobs._seal_job_params = orig_seal
        with core.JOBS_LOCK:
            new_ids = [k for k, v in core.JOBS.items() if v.get("title") == job2["title"] and k != jid2]
        cleanup_jobs(jid2, *new_ids)


def test_journal_and_vault_hygiene():
    # G6：白名单前缀 + 临时根内本人文件正常清理；非白名单/软链/外部路径不删且从日志剔除。
    tmp_dir = os.path.realpath(tempfile.gettempdir())
    stale_file = os.path.join(tmp_dir, ".yuzip-stage-test-%d" % os.getpid())
    with open(stale_file, "w") as fh:
        fh.write("tmp")
    victim_file = os.path.join(tmp_dir, "yuzip-victim-not-temp-%d" % os.getpid())
    with open(victim_file, "w") as fh:
        fh.write("keep me")
    victim_target = os.path.join(tmp_dir, "yuzip-victim-real-%d" % os.getpid())
    with open(victim_target, "w") as fh:
        fh.write("real")
    link_path = os.path.join(tmp_dir, ".YuZip-bak-link-%d" % os.getpid())
    if os.path.lexists(link_path):
        os.unlink(link_path)
    os.symlink(victim_target, link_path)
    os.utime(stale_file, (time.time() - 7200, time.time() - 7200))
    try:
        with open(vault.TEMP_JOURNAL, "w", encoding="utf-8") as fh:
            fh.write(stale_file + "\n")
            fh.write(victim_file + "\n")
            fh.write(link_path + "\n")
            fh.write("/\n")
        http_server.sweep_stale_tempfiles()
        assert not os.path.exists(stale_file), "过期白名单临时文件未被清理"
        assert os.path.exists(victim_file), "非白名单文件被误删"
        assert os.path.exists(victim_target), "软链目标被误删"
        assert os.path.islink(link_path), "软链本身未按预期保留/不在白名单删除"
        mode = stat.S_IMODE(os.stat(vault.TEMP_JOURNAL).st_mode)
        assert mode == 0o600, oct(mode)
        with open(vault.TEMP_JOURNAL, encoding="utf-8") as fh:
            remaining = fh.read()
        assert stale_file not in remaining and victim_file not in remaining and link_path not in remaining
    finally:
        for p in (stale_file, victim_file, victim_target, link_path):
            try:
                if os.path.islink(p) or os.path.isfile(p):
                    os.unlink(p)
            except OSError:
                pass

    # R1：.key 0600 创建；权限被放宽时自动收紧回 0600。
    vault._vault_key_bytes()
    key_path = vault.VAULT_KEY_FILE
    assert stat.S_IMODE(os.stat(key_path).st_mode) == 0o600
    os.chmod(key_path, 0o644)
    saved_cache = vault._VAULT_KEY
    vault._VAULT_KEY = None
    try:
        vault._vault_key_bytes()
    finally:
        vault._VAULT_KEY = saved_cache
    assert stat.S_IMODE(os.stat(key_path).st_mode) == 0o600

    # R5：set_parallel 写入目标文件为合法 JSON，不遗留 .YuZip-parallel-* 临时文件。
    core.set_parallel(5)
    with open(core.PARALLEL_FILE, encoding="utf-8") as fh:
        assert json.load(fh)["max"] == 5
    core._PARALLEL_CACHE = None
    assert not [n for n in os.listdir(os.path.dirname(core.PARALLEL_FILE)) if n.startswith(".YuZip-parallel-")]


def test_joint_contract_and_isolation():
    from yuzip_server import downloads as downloads_mod, settings as settings_mod

    # 1. /api/jobs limit 参数不被 [:3] 截断：limit=1000 应封顶 200，而不是变成 100。
    owner = "1234"
    jids = ["joint_hist_%05d" % i for i in range(210)]
    for i, jid in enumerate(jids):
        make_fake_job(jid, owner=owner, ok=True, done=True, error=None, needPassword=False,
                      result={}, started=time.time() - i)
    try:
        st, body, _ = jreq("GET", "/api/jobs?compact=1&limit=1000", uid=owner)
        clearable_returned = sum(1 for j in body.get("jobs", []) if j.get("clearable"))
        assert st == 200 and clearable_returned == 200, (st, clearable_returned)

        # 2. jobs/clear 使用集合匹配后选中语义不变（预览不删、正式只删选中且仅限本账号）。
        target = jids[0]
        other = jids[1]
        st, body, _ = jreq("POST", "/api/jobs/clear", body={"preview": True, "ids": [target, "missing"]}, uid=owner)
        assert st == 200 and body["ids"] == [target], (st, body)
        assert target in core.JOBS, "preview 不应删除任务"
        st, body, _ = jreq("POST", "/api/jobs/clear", body={"ids": [target]}, uid=owner)
        assert st == 200 and body["ids"] == [target] and target not in core.JOBS and other in core.JOBS, (st, body)
    finally:
        cleanup_jobs(*jids)

    # 3. 单飞只合并纯列目录：并发 /api/preview（不同 dest）与 /api/list 共享一次列目录，但目标目录互不串台。
    archive = os.path.join(TMP_ROOT, "joint-flight.zip")
    with open(archive, "wb") as fh:
        fh.write(b"PK\x05\x06" + b"\x00" * 18)
    dest_a = os.path.join(TMP_ROOT, "target-A")
    dest_b = os.path.join(TMP_ROOT, "target-B")
    calls = {"n": 0}
    lock = threading.Lock()

    def fake_auto_list(job, data):
        with lock:
            calls["n"] += 1
        time.sleep(0.2)
        return ({"path": archive, "entries": [{"Path": "a/b.txt", "Size": 12}], "count": 1}, None)

    def fake_preview(data, entries, uid):
        return {"target": os.path.realpath(data.get("dest") or "/"), "paths": [], "count": 1, "limited": False}

    orig_auto, orig_preview = settings_mod.auto_list_with_password, extract.preview_overwrite
    settings_mod.auto_list_with_password = fake_auto_list
    extract.preview_overwrite = fake_preview
    barrier = threading.Barrier(3)
    got = {}

    def run_one(kind):
        barrier.wait(5)
        if kind == "A":
            got[kind] = jreq("POST", "/api/preview", body={"path": archive, "dest": dest_a, "members": ["a/b.txt"]}, uid=owner)
        elif kind == "B":
            got[kind] = jreq("POST", "/api/preview", body={"path": archive, "dest": dest_b, "members": ["a/b.txt"]}, uid=owner)
        else:
            got[kind] = jreq("POST", "/api/list", body={"path": archive, "paged": False}, uid=owner)

    try:
        threads = [threading.Thread(target=run_one, args=(k,)) for k in ("A", "B", "list")]
        for t in threads:
            t.start()
        for t in threads:
            t.join(10)
        assert got["A"][0] == 200 and got["A"][1].get("target") == os.path.realpath(dest_a), got["A"]
        assert got["B"][0] == 200 and got["B"][1].get("target") == os.path.realpath(dest_b), got["B"]
        assert got["list"][0] == 200 and got["list"][1].get("entries") and "target" not in got["list"][1], got["list"][1]
        assert calls["n"] == 1, "并发列表与预览应合并为一次列目录，实际 %s" % calls["n"]
    finally:
        settings_mod.auto_list_with_password = orig_auto
        extract.preview_overwrite = orig_preview

    # 4. /api/downloads revision 未变返回轻量心跳，变更或缺省返回完整视图。
    dkey = str(int(owner))
    fake_view = {"revision": "rev-joint-1", "connected": True, "sessionSaved": True, "rules": [{"id": "r1"}]}
    downloads_mod._DOWNLOAD_VIEWS[dkey] = fake_view
    downloads_mod._DOWNLOAD_VIEW_SIG[dkey] = downloads_mod._download_file_sig(owner)
    try:
        st, body, _ = jreq("POST", "/api/downloads", body={"action": "list", "revision": "rev-joint-1"}, uid=owner)
        assert st == 200 and body.get("unchanged") is True and "rules" not in body and body.get("revision") == "rev-joint-1", (st, body)
        st, body, _ = jreq("POST", "/api/downloads", body={"action": "list", "revision": "rev-old"}, uid=owner)
        assert st == 200 and not body.get("unchanged") and body.get("rules"), (st, body)
        st, body, _ = jreq("POST", "/api/downloads", body={"action": "list"}, uid=owner)
        assert st == 200 and body.get("revision") == "rev-joint-1" and "unchanged" not in body, (st, body)
    finally:
        downloads_mod._DOWNLOAD_VIEWS.pop(dkey, None)
        downloads_mod._DOWNLOAD_VIEW_SIG.pop(dkey, None)

    # 5. /api/browse 参数类型严格校验（字符串 "false" 不再被 bool() 静默当真）。
    st, body, _ = jreq("POST", "/api/browse", body={"path": "/vol1/x", "dirsOnly": "false"}, uid=owner)
    assert st == 400 and "dirsOnly" in body["error"], (st, body)
    st, body, _ = jreq("POST", "/api/browse", body={"path": "/vol1/x", "query": {"q": 1}}, uid=owner)
    assert st == 400 and "query" in body["error"], (st, body)

    # 6. stat_sources scandir 遍历统计准确：文件大小、嵌套目录与目录软链去重一致，文件数上限生效。
    sroot = os.path.join(TMP_ROOT, "stat-tree")
    sub = os.path.join(sroot, "sub")
    os.makedirs(sub)
    for i in range(10):
        with open(os.path.join(sroot, "f%d.bin" % i), "wb") as fh:
            fh.write(b"a" * 100)
    for i in range(5):
        with open(os.path.join(sub, "s%d.bin" % i), "wb") as fh:
            fh.write(b"b" * 20)
    os.symlink(sub, os.path.join(sroot, "sub-link"))
    orig_sp, orig_acl = pathutil.safe_path, pathutil._yz_acl.acl_denied
    orig_max = core.STAT_MAX_FILES
    pathutil.safe_path = lambda raw, must_exist=False: os.path.realpath(raw)
    pathutil._yz_acl.acl_denied = lambda *a, **k: False
    try:
        items = pathutil.stat_sources([sroot], owner)
        assert items[0]["files"] == 15 and items[0]["size"] == 1100 and items[0]["error"] == "", items
        core.STAT_MAX_FILES = 5
        items = pathutil.stat_sources([sroot], owner)
        assert items[0]["files"] == 5 and "前 5 个" in items[0]["error"], items
    finally:
        pathutil.safe_path, pathutil._yz_acl.acl_denied = orig_sp, orig_acl
        core.STAT_MAX_FILES = orig_max


def test_vaultid_bad_entry_rejected():
    # 单条解密失败条目仍按契约在 vault_list/reveal 中脱敏为空串，但通过 vaultId 引用时必须明确 400 拒绝。
    import base64
    import hashlib

    def stub_xor(key, iv, data):
        out = bytearray()
        counter = 0
        while len(out) < len(data):
            out.extend(hashlib.sha256(key + iv + counter.to_bytes(4, "big")).digest())
            counter += 1
        return bytes(a ^ b for a, b in zip(data, out))

    vf = vault.VAULT_FILE
    orig_bytes = open(vf, "rb").read() if os.path.exists(vf) else None
    orig_xor = vault._vault_ctr_xor
    vault._vault_ctr_xor = stub_xor
    try:
        good_enc = vault._vault_enc("secret-pwd-123")
    finally:
        vault._vault_ctr_xor = orig_xor

    bad_enc = "enc:" + base64.b64encode(b"tiny").decode("ascii")
    db = vault._vault_load()
    good_id, bad_id = "vault-good-joint", "vault-bad-joint"
    key = vault._vault_key("1000")
    db[key] = [
        {"id": good_id, "password": good_enc, "label": "good"},
        {"id": bad_id, "password": bad_enc, "label": "bad"},
    ]
    with open(vf, "w", encoding="utf-8") as fh:
        json.dump(db, fh, ensure_ascii=False)
    os.chmod(vf, 0o600)
    vault._VAULT_CACHE["sig"] = None
    vault._VAULT_CACHE["data"] = None

    seen_passwords = []
    orig_route = http_server._POST_ROUTES.get("/api/list")

    def fake_list(handler, data, uid):
        seen_passwords.append(data.get("password"))
        http_server._yz_http_helpers.json_response(handler, 200, {"ok": True})

    http_server._POST_ROUTES["/api/list"] = fake_list
    vault._vault_ctr_xor = stub_xor
    try:
        assert vault.vault_entry_is_bad("1000", bad_id) is True
        assert vault.vault_entry_is_bad("1000", good_id) is False

        st, body, _ = jreq("POST", "/api/list", body={"path": "/vol1/x/a.zip", "password": {"vaultId": bad_id}}, uid="1000")
        assert st == 400 and "已损坏" in body.get("error", ""), (st, body)
        assert seen_passwords == [], seen_passwords

        st, body, _ = jreq("POST", "/api/list", body={"path": "/vol1/x/a.zip", "password": {"vaultId": good_id}}, uid="1000")
        assert st == 200 and seen_passwords == ["secret-pwd-123"], (st, body, seen_passwords)

        # 原有 list/reveal 脱敏契约保持不变。
        st, body, _ = jreq("POST", "/api/vault", body={"action": "reveal", "id": bad_id}, uid="1000")
        assert st == 200 and body.get("password") == "", (st, body)
    finally:
        vault._vault_ctr_xor = orig_xor
        if orig_route is not None:
            http_server._POST_ROUTES["/api/list"] = orig_route
        if orig_bytes is not None:
            with open(vf, "wb") as fh:
                fh.write(orig_bytes)
        elif os.path.exists(vf):
            os.unlink(vf)
        vault._VAULT_CACHE["sig"] = None
        vault._VAULT_CACHE["data"] = None


def test_vault_label_type_rejected():
    # _post_vault：非字符串 label 在边界直接 400（而非 AttributeError -> 500），且不回显密码。
    uid = "424242"
    secret_pwd = "vault-label-secret-pw-987"
    try:
        for bad_label in (123, [], [1], {}, True):
            for action in ("save", "update"):
                st, body, raw = jreq("POST", "/api/vault", body={
                    "action": action, "id": "nonexistent", "password": secret_pwd, "label": bad_label,
                }, uid=uid)
                assert st == 400 and body.get("ok") is not True, (action, bad_label, st, raw)
                assert secret_pwd not in raw, raw

        # 未传 label 或 label=None 保持原有行为（save 生成默认时间备注，update 不改备注）。
        st, body, _ = jreq("POST", "/api/vault", body={"action": "save", "password": secret_pwd}, uid=uid)
        assert st == 200 and body.get("ok") is True and len(body["items"]) == 1, (st, body)
        item_id = body["items"][0]["id"]
        st, body, _ = jreq("POST", "/api/vault", body={
            "action": "update", "id": item_id, "password": secret_pwd, "label": None,
        }, uid=uid)
        assert st == 200 and body["items"][0]["id"] == item_id and body["items"][0]["label"], (st, body)
        st, body, _ = jreq("POST", "/api/vault", body={
            "action": "save", "password": secret_pwd + "-2", "label": "正常备注",
        }, uid=uid)
        assert st == 200 and any(it["label"] == "正常备注" for it in body["items"]), (st, body)
    finally:
        with vault.VAULT_LOCK:
            db = vault._vault_load()
            db.pop(vault._vault_key(uid), None)
            vault._vault_save(db)
        vault._VAULT_CACHE["sig"] = None
        vault._VAULT_CACHE["data"] = None


def main():
    srv = http_server.UnixServer(SOCK_PATH, http_server.Handler)
    os.chmod(SOCK_PATH, 0o600)
    thread = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True)
    thread.start()
    tests = [
        test_auth_identity_and_ownership,
        test_g5_content_type_and_cross_site,
        test_uncovered_routes_and_params,
        test_internal_error_no_path_leak,
        test_s1_admin_header_boundary,
        test_sync_quota_429_and_timeout_503,
        test_g2_concurrent_retry_claim,
        test_journal_and_vault_hygiene,
        test_joint_contract_and_isolation,
        test_vaultid_bad_entry_rejected,
        test_vault_label_type_rejected,
    ]
    try:
        for fn in tests:
            fn()
            print("PASS %s" % fn.__name__, flush=True)
    finally:
        srv.shutdown()
        srv.server_close()
    _cleanup_tmp()
    print("ALL %d HTTP security tests passed" % len(tests), flush=True)


if __name__ == "__main__":
    main()
