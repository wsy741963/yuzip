#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""并发槽位、子进程回收、tar 管道、/volN 临时日志与下载锁/心跳的独立回归测试。

纯标准库实现，不依赖 7z 或原生 .so：run7z 用临时 shell 脚本模拟子进程输出。
运行：python3 -B tools/test_concurrency_fixes.py
"""
import collections
import contextlib
import errno
import io
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest.mock as mock

sys.dont_write_bytecode = True
os.environ["PYTHONDONTWRITEBYTECODE"] = "1"

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SRC_DIR = os.path.join(REPO_ROOT, "src")
TMP_ROOT = tempfile.mkdtemp(prefix="yuzip-conc-fix-")
APPDEST = os.path.join(TMP_ROOT, "appdest")
PKGVAR = os.path.join(TMP_ROOT, "pkgvar")
os.makedirs(APPDEST, mode=0o700)
os.makedirs(PKGVAR, mode=0o700)

for _k, _v in (
    ("TRIM_APPDEST", APPDEST),
    ("TRIM_PKGVAR", PKGVAR),
    ("YUZIP_VAULT", os.path.join(PKGVAR, "passwords.json")),
    ("YUZIP_TEMP_JOURNAL", os.path.join(PKGVAR, "tempfiles.journal")),
    ("YUZIP_PARALLEL_FILE", os.path.join(PKGVAR, "parallel.json")),
    ("YUZIP_DEV_NO_ACL", "0"),
):
    os.environ[_k] = _v
sys.path.insert(0, SRC_DIR)

import atexit  # noqa: E402


@atexit.register
def _cleanup():
    shutil.rmtree(TMP_ROOT, ignore_errors=True)


from yuzip_server import (  # noqa: E402
    batch, config, core, downloads, http_helpers, http_server, jobs, listing, runner, vault,
)


def _make_exec(path, body):
    with open(path, "w", encoding="utf-8") as fh:
        fh.write("#!/bin/sh\n" + body)
    os.chmod(path, 0o755)
    return path


def _make_job():
    job = jobs.ephemeral_job("test")
    job["log"] = collections.deque(maxlen=200)
    return job


class _SlowSink:
    """消费远慢于子进程输出的 sink，确保 maxsize=64 的输出队列迅速写满。"""

    def __init__(self, delay=0.01):
        self.delay = delay

    def feed(self, chunk):
        time.sleep(self.delay)

    def finish(self):
        return ""


def test_sync_slot_uid_mutex_timeout_and_deadline():
    orig_limit = core.heavy_limit
    core.heavy_limit = lambda: 4
    orig_running = core._RUNNING
    core._RUNNING = 0
    try:
        # 1) 同一 uid 并发进入临界区的最大并发数恒为 1。
        max_seen = [0]
        cur = [0]
        state_lock = threading.Lock()
        start = threading.Barrier(2, timeout=5)

        def same_uid_worker():
            start.wait(5)
            with jobs.sync_slot(timeout=5, uid="1001"):
                with state_lock:
                    cur[0] += 1
                    max_seen[0] = max(max_seen[0], cur[0])
                time.sleep(0.2)
                with state_lock:
                    cur[0] -= 1

        ts = [threading.Thread(target=same_uid_worker) for _ in range(2)]
        for t in ts:
            t.start()
        for t in ts:
            t.join(10)
        assert not any(t.is_alive() for t in ts)
        assert max_seen[0] == 1, max_seen

        # 2) 不同 uid 可同时进入同步槽。
        both_in = threading.Barrier(2, timeout=3)
        outcomes = []

        def diff_uid_worker(uid):
            try:
                with jobs.sync_slot(timeout=5, uid=uid):
                    both_in.wait(3)
                outcomes.append(True)
            except Exception as exc:
                outcomes.append(exc)

        ts = [threading.Thread(target=diff_uid_worker, args=(u,)) for u in ("2001", "2002")]
        for t in ts:
            t.start()
        for t in ts:
            t.join(10)
        assert outcomes == [True, True], outcomes

        # 3) 同账号槽被占用时拿不到槽按 deadline 抛 TimeoutError，取消抛 RuntimeError。
        first_in = threading.Event()
        release_first = threading.Event()

        def holder():
            with jobs.sync_slot(timeout=5, uid="3001"):
                first_in.set()
                release_first.wait(5)

        ht = threading.Thread(target=holder)
        ht.start()
        try:
            assert first_in.wait(3)
            t0 = time.monotonic()
            try:
                with jobs.sync_slot(timeout=0.4, uid="3001"):
                    raise AssertionError("不应在他人持同账号槽时进入")
            except TimeoutError:
                pass
            assert time.monotonic() - t0 < 3.0
            cancel = threading.Event()
            cancel.set()
            try:
                with jobs.sync_slot(cancel=cancel, timeout=5, uid="3001"):
                    raise AssertionError("取消状态不应进入")
            except RuntimeError:
                pass
            assert not release_first.is_set()
        finally:
            release_first.set()
            ht.join(5)

        # 4) 50 次强制超时/异常压测后，全局信号量、账号锁与计数器零泄漏。
        for i in range(50):
            if i % 2 == 0:
                held = 0
                while core.HEAVY_SYNC.acquire(blocking=False):
                    held += 1
                try:
                    with jobs.sync_slot(timeout=0.05, uid="4001"):
                        raise AssertionError("全局槽满时不应进入")
                except TimeoutError:
                    pass
                finally:
                    for _ in range(held):
                        core.HEAVY_SYNC.release()
            else:
                ulock = jobs._sync_uid_lock("4001")
                ulock.acquire()
                try:
                    with jobs.sync_slot(timeout=0.05, uid="4001"):
                        raise AssertionError("账号锁被持时不应进入")
                except TimeoutError:
                    pass
                finally:
                    ulock.release()
        for _ in range(10):
            try:
                with jobs.sync_slot(timeout=5, uid="4001"):
                    raise RuntimeError("body-error")
            except RuntimeError:
                pass
        # 兼容不带 uid 的旧调用形式。
        with jobs.sync_slot():
            pass
        assert jobs._sync_pending == 0 and jobs._sync_active == 0, (jobs._sync_pending, jobs._sync_active)
        drained = 0
        while core.HEAVY_SYNC.acquire(blocking=False):
            drained += 1
        assert drained >= core.HEAVY_CONCURRENCY, (drained, core.HEAVY_CONCURRENCY)
        for _ in range(drained):
            core.HEAVY_SYNC.release()
        ulock = jobs._sync_uid_lock("4001")
        assert ulock.acquire(blocking=False)
        ulock.release()

        # 5) SLOT_TLS.deadline 进入设置、退出恢复原值/不存在状态。
        if hasattr(config.SLOT_TLS, "deadline"):
            delattr(config.SLOT_TLS, "deadline")
        with jobs.sync_slot(timeout=5):
            d = getattr(config.SLOT_TLS, "deadline", None)
            assert isinstance(d, float) and 0 < d - time.monotonic() <= 5.0, d
        assert not hasattr(config.SLOT_TLS, "deadline")
        outer_dl = time.monotonic() + 1.0
        config.SLOT_TLS.deadline = outer_dl
        with jobs.sync_slot(timeout=5):
            # 嵌套时取内外截止时间的较小值，不丢失外层墙钟预算。
            assert config.SLOT_TLS.deadline == outer_dl
        assert config.SLOT_TLS.deadline == outer_dl
        delattr(config.SLOT_TLS, "deadline")
        with jobs.sync_slot():
            assert getattr(config.SLOT_TLS, "deadline", "missing") is None
        assert not hasattr(config.SLOT_TLS, "deadline")
    finally:
        core.heavy_limit = orig_limit
        core._RUNNING = orig_running


def test_run7z_slot_deadline_cancel_and_reap():
    script = _make_exec(
        os.path.join(TMP_ROOT, "noisy-sleep.sh"),
        'i=0\nwhile [ "$i" -lt 400 ]; do\n'
        '  printf "line-%s-0123456789abcdef0123456789abcdef\\n" "$i"\n'
        '  i=$((i+1))\n'
        'done\nexec sleep 30\n',
    )
    silent_script = _make_exec(os.path.join(TMP_ROOT, "silent-sleep.sh"), "exec sleep 30\n")
    orig_sevenz = config.SEVENZ
    spawned = []
    orig_popen = subprocess.Popen

    def tracking_popen(*args, **kwargs):
        p = orig_popen(*args, **kwargs)
        spawned.append(p)
        return p

    threads_before = threading.active_count()
    try:
        with mock.patch.object(subprocess, "Popen", side_effect=tracking_popen):
            # A) slot_deadline 到期：queue 满、reader 阻塞在 put 时也能快速抛 TimeoutError 并回收子进程。
            config.SEVENZ = script
            for _ in range(5):
                spawned.clear()
                job = _make_job()
                config.SLOT_TLS.deadline = time.monotonic() + 0.5
                t0 = time.monotonic()
                try:
                    runner.run7z(["l", "-ttar", "--", script], job=job, timeout=60,
                                 capture_log=False, listing=_SlowSink(0.01))
                    raise AssertionError("slot_deadline 到期未抛错")
                except TimeoutError as exc:
                    assert "同步请求执行超时" in str(exc), exc
                finally:
                    if hasattr(config.SLOT_TLS, "deadline"):
                        delattr(config.SLOT_TLS, "deadline")
                elapsed = time.monotonic() - t0
                assert elapsed < 3.5, elapsed
                assert len(spawned) == 1
                for p in spawned:
                    assert p.poll() is not None, "子进程未被回收"
                    assert p.stdout is not None and p.stdout.closed, "stdout 未关闭"
                assert job["procs"] == [] and job["proc"] is None

            # B) stdin 写入端被背压阻塞时同样受 slot_deadline 约束。
            config.SEVENZ = silent_script
            spawned.clear()
            config.SLOT_TLS.deadline = time.monotonic() + 0.5
            try:
                runner.run7z(["l", "--", silent_script], job=_make_job(), timeout=60,
                             stdin_data=b"x" * (2 * 1024 * 1024))
                raise AssertionError("stdin 阻塞未触发 slot_deadline 超时")
            except TimeoutError as exc:
                assert "同步请求执行超时" in str(exc), exc
            finally:
                delattr(config.SLOT_TLS, "deadline")
            assert spawned and all(p.poll() is not None for p in spawned)

            # C) 队列满时取消任务：同样快速退出、无孤儿进程、reader 不残留。
            config.SEVENZ = script
            threads_mid = threading.active_count()
            for _ in range(3):
                spawned.clear()
                job = _make_job()
                ev = threading.Event()
                job["_cancel_event"] = ev
                timer = threading.Timer(0.4, ev.set)
                timer.start()
                try:
                    runner.run7z(["l", "-ttar", "--", script], job=job, timeout=60,
                                 capture_log=False, listing=_SlowSink(0.01))
                    raise AssertionError("取消未抛错")
                except RuntimeError as exc:
                    assert "取消" in str(exc), exc
                finally:
                    timer.cancel()
                    timer.join(timeout=1)
                assert spawned and all(p.poll() is not None for p in spawned)
                assert spawned[0].stdout.closed

            # D) 非 slot_deadline 的普通停滞超时仍保持原 RuntimeError 文案（兼容既有断言）。
            config.SEVENZ = silent_script
            spawned.clear()
            t0 = time.monotonic()
            try:
                runner.run7z(["l", "--", silent_script], job=_make_job(), timeout=1)
                raise AssertionError("静默进程未触发停滞超时")
            except RuntimeError as exc:
                assert "停滞超时" in str(exc), exc
            assert time.monotonic() - t0 < 5.0
            assert spawned and spawned[0].poll() is not None and spawned[0].stdout.closed

            # reader 线程 join 有超时，慢架构上允许短暂收尾；持续轮询直到稳定再断言无泄漏。
            for _ in range(30):
                if threading.active_count() - threads_before < 3:
                    break
                time.sleep(0.1)
            threads_after = threading.active_count()
            assert threads_after - threads_before < 3, (threads_before, threads_mid, threads_after)
    finally:
        config.SEVENZ = orig_sevenz


class _FakeStream:
    def __init__(self):
        self.closed = False

    def close(self):
        self.closed = True


class _FakeProc:
    def __init__(self, rc=None):
        self.returncode = rc
        self.stdout = _FakeStream()
        self.killed = False
        self.terminated = False
        self.waited = []

    def poll(self):
        return self.returncode

    def kill(self):
        self.killed = True
        if self.returncode is None:
            self.returncode = -9

    def terminate(self):
        self.terminated = True
        if self.returncode is None:
            self.returncode = -15

    def wait(self, timeout=None):
        self.waited.append(timeout)
        if self.returncode is None:
            self.returncode = 0
        return self.returncode


def test_tar_list_pipeline_cleanup_and_rc():
    job = _make_job()
    p1 = _FakeProc()
    orig_popen = subprocess.Popen

    def popen_eagain(cmd, *a, **kw):
        if "x" in cmd:
            return p1
        raise OSError(errno.EAGAIN, "Resource temporarily unavailable")

    with mock.patch.object(subprocess, "Popen", side_effect=popen_eagain):
        try:
            listing._tar_list_pipeline(job, "/nonexistent/a.tar.gz")
            raise AssertionError("第二个 Popen EAGAIN 未抛出")
        except OSError as exc:
            assert exc.errno == errno.EAGAIN
    assert p1.killed, "p2 启动失败时 p1 未被 kill"
    assert p1.stdout.closed, "p2 启动失败时 p1.stdout 未关闭"
    assert job.get("procs") == [] and job.get("proc") is None, job

    # p1.returncode 非 (0,1,None) 时抛数据校验错误，且进程回收不覆盖该异常、已退出进程不再补杀。
    p1b, p2b = _FakeProc(), _FakeProc()

    def fake_pump(job_arg, procs, **kwargs):
        assert procs == [p1b, p2b]
        p1b.returncode = 2
        p2b.returncode = 0
        job_arg["procs"] = []
        job_arg["proc"] = None
        return ""

    with mock.patch.object(subprocess, "Popen", side_effect=[p1b, p2b]), \
            mock.patch.object(runner, "_pump_pipeline", side_effect=fake_pump):
        try:
            listing._tar_list_pipeline(job, "/nonexistent/a.tar.gz")
            raise AssertionError("p1 退出码 2 未触发报错")
        except RuntimeError as exc:
            assert "退出码 2" in str(exc), exc
    assert not p1b.killed and not p2b.killed, "已正常结束的进程不应被补杀"
    assert p1b.stdout.closed and p2b.stdout.closed
    assert job.get("procs") == [] and job.get("proc") is None

    # returncode=1 属允许值（tar 对末尾块告警），正常返回 tail。
    p1c, p2c = _FakeProc(), _FakeProc()

    def fake_pump_ok(job_arg, procs, on_line=None, **kwargs):
        p1c.returncode = 1
        p2c.returncode = 0
        if on_line:
            on_line("Path = a.txt")
        return "Path = a.txt"

    with mock.patch.object(subprocess, "Popen", side_effect=[p1c, p2c]), \
            mock.patch.object(runner, "_pump_pipeline", side_effect=fake_pump_ok):
        out = listing._tar_list_pipeline(_make_job(), "/nonexistent/a.tar.gz")
        assert out == "Path = a.txt", out


def test_vol_journal_sweep_and_protection():
    # 先用默认 /volN 正则验证纯路径判定。
    assert http_server._in_allowed_temp_area("/vol1/share/a/.yuzip-stage-x", "/vol1/share/a") is True
    assert http_server._in_allowed_temp_area("/vol2", "/") is False
    assert http_server._in_allowed_temp_area("/", "/") is False
    assert http_server._in_allowed_temp_area("/notvol/share/x", "/notvol/share") is False

    base = os.path.join(TMP_ROOT, "vol-journal-case")
    allowed_tmp = os.path.join(base, "allowed-tmp")
    fake_vol_real = os.path.join(base, "vol1")
    share = os.path.join(fake_vol_real, "share")
    outside_zone = os.path.join(base, "escape-zone")
    for d in (allowed_tmp, share, outside_zone):
        os.makedirs(d, mode=0o700, exist_ok=True)

    orig_vol_re, orig_root_re = config.VOL_RE, config.VOL_ROOT_RE
    config.VOL_RE = re.compile(r"^" + re.escape(os.path.realpath(fake_vol_real)) + r"(/|$)")
    config.VOL_ROOT_RE = re.compile(r"^" + re.escape(os.path.realpath(fake_vol_real)) + r"$")

    old_ts = time.time() - 7200
    now_ts = time.time()
    cutoff = time.time() - http_server.STALE_TEMP_SECONDS

    fresh_file = os.path.join(share, ".yuzip-stage-fresh")
    stale_file = os.path.join(share, ".YuZip-aes-stale")
    fresh_dir = os.path.join(share, ".yuzip-stage-freshdir")
    stale_dir = os.path.join(share, "YuZip-split-staledir")
    restore_dir = os.path.join(share, ".yuzip-restore-backup")
    victim_file = os.path.join(share, "keep-user-data.zip")
    outside_victim = os.path.join(base, "outside-secret.txt")
    escape_target = os.path.join(outside_zone, ".yuzip-stage-escape-target")
    transient_file = os.path.join(allowed_tmp, ".yuzip-stage-transient")

    for p in (fresh_file, stale_file, victim_file, outside_victim, transient_file):
        with open(p, "w", encoding="utf-8") as fh:
            fh.write("data-" + os.path.basename(p))
    os.makedirs(fresh_dir)
    with open(os.path.join(fresh_dir, "inner.txt"), "w") as fh:
        fh.write("inner")
    os.makedirs(stale_dir)
    os.makedirs(restore_dir)
    with open(os.path.join(restore_dir, "backup.bin"), "w") as fh:
        fh.write("ORIGINAL-BACKUP")
    os.makedirs(escape_target)
    with open(os.path.join(escape_target, "precious.bin"), "w") as fh:
        fh.write("PRECIOUS")

    sym_link = os.path.join(share, ".YuZip-bak-link")
    os.symlink(outside_victim, sym_link)

    for p in (stale_file, stale_dir, restore_dir, victim_file, outside_victim, escape_target, sym_link):
        os.utime(p, (old_ts, old_ts), follow_symlinks=False)
    for p in (fresh_file, fresh_dir, transient_file):
        os.utime(p, (now_ts, now_ts), follow_symlinks=False)

    dead_record = os.path.join(share, ".yuzip-stage-already-gone")
    dotdot_escape = os.path.join(allowed_tmp, ".yuzip-stage-a", "..", "..", "escape-zone",
                                ".yuzip-stage-escape-target")
    # 校验 dotdot_escape 解析后的真实目标确为 escape_target。
    assert os.path.realpath(dotdot_escape) == os.path.realpath(escape_target)

    journal_path = os.path.join(base, "journal", "tempfiles.journal")
    os.makedirs(os.path.dirname(journal_path), mode=0o700)
    entries = [fresh_file, fresh_dir, transient_file, stale_file, stale_dir,
               restore_dir, victim_file, sym_link, dead_record, dotdot_escape,
               "/vol1/.yuzip-restore-root-level"]
    with open(journal_path, "w", encoding="utf-8") as fh:
        for e in entries:
            fh.write(e + "\n")

    orig_target_ok = http_server._journal_target_ok
    orig_journal = vault.TEMP_JOURNAL
    orig_journal = vault.TEMP_JOURNAL
    vault.TEMP_JOURNAL = journal_path
    try:
        with mock.patch.object(http_server, "_allowed_temp_roots",
                               return_value={os.path.realpath(allowed_tmp)}), \
                mock.patch.object(http_server, "_journal_target_ok",
                                  side_effect=lambda p: (None if p == transient_file else orig_target_ok(p))):
            http_server._sweep_journal(cutoff)
        mode = stat.S_IMODE(os.stat(journal_path).st_mode)
        assert mode == 0o600, oct(mode)
        with open(journal_path, encoding="utf-8") as fh:
            remaining_lines = fh.read().splitlines()
        remaining = set(remaining_lines)

        # 未到期项与暂时 stat 失败但静态合法的项仍留在 journal 且未被删除。
        assert os.path.exists(fresh_file) and fresh_file in remaining
        assert os.path.isdir(fresh_dir) and fresh_dir in remaining
        assert os.path.exists(transient_file) and transient_file in remaining

        # 到期项已删除并从 journal 移除。
        assert not os.path.exists(stale_file) and stale_file not in remaining
        assert not os.path.exists(stale_dir) and stale_dir not in remaining

        # 死记录与恢复保护记录清理出日志；恢复备份原件绝不被删除。
        assert dead_record not in remaining
        assert os.path.isdir(restore_dir) and os.path.exists(os.path.join(restore_dir, "backup.bin"))
        for ln in remaining_lines:
            assert ".yuzip-restore-" not in ln

        # 非白名单、软链目标、.. 逃逸目标均未被删除，软链本体也未被删除。
        assert os.path.exists(victim_file) and victim_file not in remaining
        assert os.path.exists(outside_victim)
        with open(outside_victim) as fh:
            assert fh.read().startswith("data-")
        assert os.path.islink(sym_link), "软链本体被误删"
        assert os.path.isdir(escape_target) and os.path.exists(os.path.join(escape_target, "precious.bin"))
    finally:
        vault.TEMP_JOURNAL = orig_journal
        config.VOL_RE, config.VOL_ROOT_RE = orig_vol_re, orig_root_re


def test_downloads_unchanged_checked_and_locking():
    uid = "987654"
    key = str(int(uid))
    dl_dir = os.path.join(TMP_ROOT, "downloads-var")
    os.makedirs(dl_dir, exist_ok=True)
    orig_var = downloads.sources.DOWNLOAD_VAR
    downloads.sources.DOWNLOAD_VAR = dl_dir
    try:
        state = {
            "version": downloads._DOWNLOAD_VERSION,
            "connected": True,
            "providerErrors": {},
            "checkInterval": 3,
            "monitors": {},
            "submitted": [],
            "delivered": [],
            "dedupPaths": {},
            "rules": [
                {"id": "r1", "enabled": True, "providers": ["fnos"], "source": "", "dest": "",
                 "recursive": True, "born": {"fnos": 1}},
                {"id": "r2", "enabled": True, "providers": ["fnos"], "source": "/vol1/s", "dest": "",
                 "recursive": False, "born": {"fnos": 1}},
            ],
        }
        with downloads._locked_downloads(uid, timeout=2):
            downloads._save_downloads(uid, state)
            view = downloads._download_view(uid, state)
        rev = view["revision"]
        downloads._DOWNLOAD_STATUS[(uid, "r1")] = (1700000000.5, "", "")
        hb1 = downloads.download_action(uid, {"action": "list", "revision": rev})
        assert hb1.get("unchanged") is True and "rules" not in hb1, hb1
        assert hb1.get("checked") == {"r1": 1700000000.5, "r2": None}, hb1

        # 后台检查更新了 checked，但文件签名/revision 未变 -> 心跳仍携带最新 checked（不冻结）。
        downloads._DOWNLOAD_STATUS[(uid, "r1")] = (1700000123.0, "", "")
        hb2 = downloads.download_action(uid, {"action": "list", "revision": rev})
        assert hb2.get("checked", {}).get("r1") == 1700000123.0, hb2

        # _locked_downloads 有界获取超时。
        lock = downloads._download_lock(uid)
        lock.acquire()
        result_err = []

        def try_lock():
            t0 = time.monotonic()
            try:
                with downloads._locked_downloads(uid, timeout=0.4):
                    result_err.append("acquired")
            except ValueError as exc:
                result_err.append((str(exc), time.monotonic() - t0))

        lt = threading.Thread(target=try_lock)
        lt.start()
        lt.join(3)
        lock.release()
        assert len(result_err) == 1 and isinstance(result_err[0], tuple), result_err
        assert "下载状态正在更新" in result_err[0][0] and result_err[0][1] < 2.5, result_err

        # 手动 check 在慢 _reconcile_provider 期间不持账号锁；并发的 interval/pause 不被旧快照覆盖。
        with downloads._locked_downloads(uid, timeout=2):
            cur = downloads._load_downloads(uid)
            cur["rules"][1]["enabled"] = True
            downloads._save_downloads(uid, cur)

        slow_started = threading.Event()
        resume_check = threading.Event()

        def slow_reconcile(u, work_state, provider, provider_rules, runs, order, prefs_cache, **kw):
            for r in provider_rules:
                m = downloads._monitor_for(work_state, provider)
                entry = downloads._register_task(m, "task-key-1")
                entry[1] = downloads._TASK_DONE
                runs[r["id"]]["touched"] = True
                runs[r["id"]]["inspected"] = 1
            slow_started.set()
            assert resume_check.wait(6), "等待并发 UI 操作超时"
            for r in provider_rules:
                for wr in work_state["rules"]:
                    if wr["id"] == r["id"]:
                        wr["last"] = "本次检查 1 条完成记录，提交 0 个压缩包"
            return True, True

        check_out = []

        def run_check():
            check_out.append(downloads.download_action(uid, {"action": "check", "id": "r1"}))

        downloads._DOWNLOAD_BASELINE_ONCE.discard((uid, "fnos"))
        with mock.patch.object(downloads, "_reconcile_provider", side_effect=slow_reconcile), \
                mock.patch.object(downloads.acl, "fresh_scope", return_value=contextlib.nullcontext()):
            ct = threading.Thread(target=run_check)
            ct.start()
            try:
                assert slow_started.wait(3), "手动 check 未进入慢检查"
                t0 = time.monotonic()
                iv = downloads.download_action(uid, {"action": "interval", "seconds": "7"})
                pv = downloads.download_action(uid, {"action": "pause", "id": "r2"})
                ui_elapsed = time.monotonic() - t0
                assert ui_elapsed < 1.5, ui_elapsed
                assert iv["checkInterval"] == 7 and pv["rules"][1]["enabled"] is False
                assert ct.is_alive(), "慢检查尚未结束时 UI 操作不应被阻塞等待检查完成"
            finally:
                resume_check.set()
            ct.join(5)
        assert not ct.is_alive(), "手动 check 线程未结束"
        assert len(check_out) == 1
        final_view = downloads.download_action(uid, {"action": "list"})
        rules_by_id = {r["id"]: r for r in final_view["rules"]}
        assert rules_by_id["r2"]["enabled"] is False, "检查结束时覆盖了并发 pause"
        assert final_view["checkInterval"] == 7, "检查结束时覆盖了并发 interval"
        assert rules_by_id["r1"]["last"].startswith("本次检查 1 条完成记录"), rules_by_id["r1"]
        assert downloads._next_check_for(uid) is not None

        # 预检/检查后台入口在非并发时正常跑完并更新 _DOWNLOAD_NEXT。
        downloads._DOWNLOAD_NEXT.pop(uid, None)
        with mock.patch.object(downloads, "_reconcile_provider", return_value=(False, True)) as rec_mock, \
                mock.patch.object(downloads.acl, "fresh_scope", return_value=contextlib.nullcontext()):
            downloads._download_check_uid(uid)
        assert rec_mock.call_count >= 1 and downloads._next_check_for(uid) is not None
    finally:
        downloads.sources.DOWNLOAD_VAR = orig_var
        for k in ("_DOWNLOAD_VIEWS", "_DOWNLOAD_VIEW_SIG", "_DOWNLOAD_NEXT"):
            getattr(downloads, k).pop(key, None)
        downloads._DOWNLOAD_USERS.discard(uid)
        downloads._DOWNLOAD_BASELINE_ONCE.discard((uid, "fnos"))
        for r_id in ("r1", "r2"):
            downloads._DOWNLOAD_STATUS.pop((uid, r_id), None)


def test_listing_estimates_and_list_flight():
    short = [{"Path": "a.txt", "Size": "1", "Attributes": "-"}]
    with_fixed = [{"Path": "a.txt", "Size": "1", "Attributes": "-", "FixedPath": "目录/" * 5000}]
    assert listing._estimate_entries_bytes(with_fixed) > listing._estimate_entries_bytes(short) + 40000

    # 正常大小列表（含分页索引）不会被误判超过 96 MiB。
    arc = os.path.join(TMP_ROOT, "est-sample.zip")
    with open(arc, "wb") as fh:
        fh.write(b"PK\x05\x06" + b"\x00" * 18)
    entries = [{"Path": "folder/file-%d.txt" % i, "Size": "12", "Folder": False} for i in range(3500)]
    result = {"path": arc, "entries": entries}
    with listing._SELECTION_LOCK:
        before_tokens = set(listing._SELECTIONS)
    try:
        with mock.patch.object(listing, "selection_identity", return_value=("dev", 1, 1, 1)):
            listing._compact_listing(result, "1000", paged=True)
        assert result.get("paged") is True and "listingId" in result
        with listing._SELECTION_LOCK:
            row = listing._SELECTIONS[result["listingId"]]
            assert row[5] < 16 * 1024 * 1024, row[5]
    finally:
        with listing._SELECTION_LOCK:
            for tok in set(listing._SELECTIONS) - before_tokens:
                listing._SELECTIONS.pop(tok, None)

    # list_flight 跟随者超时不再并发重跑 work()。
    class _StuckEvent:
        def wait(self, timeout=None):
            return False

        def is_set(self):
            return False

    stuck = listing._ListFlight()
    stuck.event = _StuckEvent()
    key = ("flight-test-key",)
    with listing._LIST_FLIGHTS_LOCK:
        listing._LIST_FLIGHTS[key] = stuck
    calls = []
    try:
        try:
            listing.list_flight(key, lambda: calls.append(1) or {"entries": []})
            raise AssertionError("跟随者超时应抛 TimeoutError 而非重跑 work()")
        except TimeoutError:
            pass
        assert calls == []
    finally:
        with listing._LIST_FLIGHTS_LOCK:
            listing._LIST_FLIGHTS.pop(key, None)


def test_history_maintenance_hourly_journal_sweep():
    calls = {"sweep_jobs": 0}
    temp_at_ticks = []

    class _Stop(Exception):
        pass

    orig_sleep = time.sleep

    def fake_sleep(sec):
        if calls["sweep_jobs"] >= 122:
            raise _Stop()

    def fake_sweep_jobs():
        calls["sweep_jobs"] += 1

    real_sweep = http_server.sweep_stale_tempfiles

    def fake_temp_sweep(protect_active=False):
        assert protect_active is True, "运行期清扫必须保护活跃任务暂存"
        temp_at_ticks.append(calls["sweep_jobs"])
        if len(temp_at_ticks) == 1:
            raise RuntimeError("模拟清扫异常不应杀死维护线程")

    with mock.patch.object(time, "sleep", side_effect=fake_sleep), \
            mock.patch.object(jobs, "sweep_jobs", side_effect=fake_sweep_jobs), \
            mock.patch.object(http_server, "sweep_stale_tempfiles", side_effect=fake_temp_sweep):
        try:
            jobs._history_maintenance()
        except _Stop:
            pass
    assert temp_at_ticks == [60, 120], temp_at_ticks


def test_nosniff_and_origin_unit():
    class FakeHandler:
        def __init__(self):
            self.headers_sent = {}
            self.wfile = io.BytesIO()

        def send_response(self, code):
            self.code = code

        def send_header(self, k, v):
            self.headers_sent[k] = v

        def end_headers(self):
            pass

    fh = FakeHandler()
    http_helpers.json_response(fh, 200, {"ok": True})
    assert fh.headers_sent.get("X-Content-Type-Options") == "nosniff", fh.headers_sent
    assert http_server._origin_matches_host("https://a.example.com:33085", "a.example.com") is True
    assert http_server._origin_matches_host("https://a.example.com:random", "a.example.com:5666") is False
    assert http_server._origin_matches_host("https://a.example.com", "[::1]junk") is False
    assert http_server._origin_matches_host("https://b.example.com:33085", "a.example.com") is False
    assert http_server._origin_matches_host("file://a.example.com", "a.example.com") is False
    assert http_server._origin_matches_host("https://a.example.com", "") is False


def test_frontend_download_poll_via_node():
    node = shutil.which("node")
    assert node, "未找到 node 可执行文件"
    js_path = os.path.join(SRC_DIR, "app_modules", "10-downloads.js")
    harness = r"""
const fs = require('fs');
const vm = require('vm');
const assert = require('assert');
const src = fs.readFileSync(process.argv[1], 'utf8');
function makeEl() {
  return new Proxy({}, {
    get(target, prop) {
      if (prop in target) return target[prop];
      if (prop === 'querySelectorAll') return () => [];
      if (prop === 'classList') return {add(){}, remove(){}, toggle(){}};
      if (prop === 'append' || prop === 'replaceChildren' || prop === 'setAttribute'
          || prop === 'removeAttribute' || prop === 'addEventListener' || prop === 'focus') return () => {};
      return target[prop];
    },
    set(target, prop, val) { target[prop] = val; return true; },
  });
}
const els = new Map();
const linesRendered = [];
const scheduled = [];
const sandbox = {
  console,
  setTimeout: () => 1,
  clearTimeout: () => {},
  setInterval: () => 1,
  clearInterval: () => {},
  document: {
    hidden: false,
    activeElement: null,
    getElementById: (id) => { if (!els.has(id)) els.set(id, makeEl()); return els.get(id); },
    createElement: () => makeEl(),
    addEventListener: () => {},
  },
  activeTab: 'tasks',
  api: async () => { throw new Error('unconfigured'); },
  scheduleDownloadPoll: (view, delay) => { scheduled.push(delay); },
};
sandbox.$ = (id) => { if (!els.has(id)) els.set(id, makeEl()); return els.get(id); };
vm.createContext(sandbox);
vm.runInContext(src, sandbox);

(async () => {
  // 构造一行已渲染的规则，捕获 syncDownloadRuleDetails 的行更新。
  const scheduled = [];
  const captured = [];
  sandbox.__scheduled = scheduled;
  sandbox.captured = captured;
  vm.runInContext(`
    scheduleDownloadPoll = (view, delay) => { __scheduled.push(delay); };
    downloadRuleRows.set('r1', {
      details: {
        replaceChildren() { captured.length = 0; },
        append(node) { captured.push(node.textContent); },
      },
      detailsSig: '',
    });
    downloadStatus = {
      connected: true, sessionSaved: true, checkInterval: 3, nextCheck: 1, serverNow: 1,
      rules: [{id: 'r1', checked: 100, error: '', summary: '', last: 'ok', enabled: true}],
    };
    downloadRevision = 'rev-1';
    globalThis.__setApi = (fn) => { api = fn; };
    globalThis.__getStatus = () => downloadStatus;
    globalThis.__getFailures = () => downloadPollFailures;
  `, sandbox);

  // 1) unchanged 心跳更新 checked 并同步行详情。
  sandbox.__setApi(async () => ({unchanged: true, revision: 'rev-1', nextCheck: 4, serverNow: 10,
                                 checked: {r1: 1700000000}}));
  await sandbox.pollDownloadStatus();
  assert.strictEqual(sandbox.__getStatus().rules[0].checked, 1700000000);
  const cap = sandbox.__captured || captured;
  assert.ok(cap.some(t => t.startsWith('最近检查 ')), 'unchanged 未刷新最近检查文本: ' + JSON.stringify(cap));

  // 2) 失败指数退避（1s -> 2s -> 4s）与成功后清零。
  sandbox.__setApi(async () => { throw new Error('network down'); });
  await sandbox.pollDownloadStatus();
  await sandbox.pollDownloadStatus();
  await sandbox.pollDownloadStatus();
  assert.strictEqual(sandbox.__getFailures(), 3);
  const delays = sandbox.__scheduled.slice(-3);
  assert.deepStrictEqual(delays, [1000, 2000, 4000], delays);

  sandbox.__setApi(async () => ({unchanged: true, revision: 'rev-1', nextCheck: 4, serverNow: 11, checked: {}}));
  await sandbox.pollDownloadStatus();
  assert.strictEqual(sandbox.__getFailures(), 0);

  console.log('node vm poll checks passed');
})().catch(err => { console.error(err); process.exit(1); });
"""
    # pollDownloadStatus 是函数声明，vm 下挂在全局对象上；确保脚本顶层引用可达。
    proc = subprocess.run([node, "-e", harness, js_path], capture_output=True, text=True, timeout=20)
    assert proc.returncode == 0, (proc.stdout, proc.stderr)


def test_sync_slot_queue_wait_preserves_exec_budget():
    # 同账号前序请求持锁 0.75s，后序请求排队后进入槽内时仍应拥有接近完整 1.2s 的执行预算。
    uid = "45123"
    result = {}

    def first():
        with jobs.sync_slot(timeout=1.2, uid=uid):
            time.sleep(0.75)

    def second():
        time.sleep(0.05)
        with jobs.sync_slot(timeout=1.2, uid=uid):
            result["budget_left"] = config.SLOT_TLS.deadline - time.monotonic()

    a = threading.Thread(target=first)
    b = threading.Thread(target=second)
    a.start()
    b.start()
    a.join(5)
    b.join(5)
    assert not a.is_alive() and not b.is_alive()
    assert result.get("budget_left", 0) > 0.95, result

    # 排队超时本身仍然生效。
    uid2 = "45124"
    err = []

    def holder():
        with jobs.sync_slot(timeout=2, uid=uid2):
            time.sleep(0.8)

    def waiter():
        t0 = time.monotonic()
        try:
            with jobs.sync_slot(timeout=0.25, uid=uid2):
                pass
        except TimeoutError:
            err.append(time.monotonic() - t0)

    h = threading.Thread(target=holder)
    w = threading.Thread(target=waiter)
    h.start()
    time.sleep(0.05)
    w.start()
    h.join(5)
    w.join(5)
    assert len(err) == 1 and err[0] < 0.6, err


def test_download_rule_change_keeps_task_retryable():
    uid = 45789
    dl_dir = os.path.join(TMP_ROOT, "dl-rule-change")
    os.makedirs(dl_dir, exist_ok=True)
    orig_var = downloads.sources.DOWNLOAD_VAR
    downloads.sources.DOWNLOAD_VAR = dl_dir
    src_dir = os.path.join(dl_dir, "src")
    dest_dir = os.path.join(dl_dir, "dest-orig")
    other_dest = os.path.join(dl_dir, "dest-new")
    for d in (src_dir, dest_dir, other_dest):
        os.makedirs(d, exist_ok=True)
    file_path = os.path.join(src_dir, "pack.7z")
    size = 4096
    with open(file_path, "wb") as fh:
        fh.write(b"x" * size)

    rule = {"id": "rf2", "name": "R2", "enabled": True, "source": src_dir, "dest": dest_dir,
            "providers": ["fnos"], "born": {"fnos": 0}}
    prefs = downloads._effective_settings(rule, uid)
    state = downloads._load_downloads(uid)
    state["rules"] = [dict(rule)]
    monitor = downloads._monitor_for(state, "fnos")
    monitor["seq"] = 1
    monitor["tasks"] = {"k1": [1, downloads._TASK_NEW]}
    downloads._save_downloads(uid, state)

    # 模拟检查慢扫描期间用户在磁盘上修改了规则 dest（内存 state 仍是旧规则快照）。
    disk = downloads._load_downloads(uid)
    disk["rules"][0]["dest"] = other_dest
    downloads._save_downloads(uid, disk)

    submitted = []
    created_jids = []
    try:
        def fake_submit(jid, fn, params):
            created_jids.append(jid)
            submitted.append(jid)

        identity = (file_path, 11, 22, size, 33)
        with mock.patch.object(downloads.sources, "completed_tasks", return_value={"k1": {"id": "k1"}}), \
                mock.patch.object(downloads.sources, "single_volume_groups", return_value=({}, {})), \
                mock.patch.object(downloads.sources, "task_summary", return_value=""), \
                mock.patch.object(downloads.sources, "is_seeding", return_value=False), \
                mock.patch.object(downloads.sources, "completed_files", return_value=[(file_path, size)]), \
                mock.patch.object(downloads, "verify_download", return_value=identity), \
                mock.patch.object(jobs, "submit_job", side_effect=fake_submit):
            runs = {rule["id"]: downloads._new_run()}
            downloads._reconcile_provider(uid, state, "fnos", [rule], runs, {rule["id"]: 0}, {rule["id"]: prefs})

            # 规则并发变更不得计为 already，也不得把未提交任务标记为 DONE。
            assert submitted == [], submitted
            assert runs[rule["id"]]["already"] == 0, runs[rule["id"]]
            entry = state["monitors"]["fnos"]["tasks"]["k1"]
            assert entry[1] == downloads._TASK_NEW, entry

            # 模拟 _finalize_check_state 合并回磁盘后，用户改回原设置，下一轮应能自动提交。
            disk_after = downloads._load_downloads(uid)
            downloads._merge_monitor_tasks(
                disk_after["monitors"]["fnos"], monitor, 1)
            assert disk_after["monitors"]["fnos"]["tasks"]["k1"][1] == downloads._TASK_NEW

            disk2 = downloads._load_downloads(uid)
            disk2["rules"][0]["dest"] = dest_dir
            downloads._save_downloads(uid, disk2)
            runs2 = {rule["id"]: downloads._new_run()}
            downloads._reconcile_provider(uid, state, "fnos", [rule], runs2, {rule["id"]: 0}, {rule["id"]: prefs})
            assert len(submitted) == 1, submitted
            assert runs2[rule["id"]]["added"] == 1, runs2[rule["id"]]
            assert state["monitors"]["fnos"]["tasks"]["k1"][1] == downloads._TASK_DONE
    finally:
        with core.JOBS_LOCK:
            for jid in created_jids:
                core.JOBS.pop(jid, None)
        downloads.sources.DOWNLOAD_VAR = orig_var


def test_batch_stage_protected_from_hourly_sweep():
    base = os.path.realpath(os.path.join(TMP_ROOT, "batch-sweep-case"))
    share = os.path.join(base, "vol1", "share")
    os.makedirs(share, exist_ok=True)
    p1 = os.path.join(share, "set.001")
    p2 = os.path.join(share, "set.002")
    with open(p1, "wb") as fh:
        fh.write(b"volume-one")
    with open(p2, "wb") as fh:
        fh.write(b"volume-two")

    journal_path = os.path.join(base, "journal", "tempfiles.journal")
    orig_journal = vault.TEMP_JOURNAL
    vault.TEMP_JOURNAL = journal_path
    job = {"id": "vol-sweep-1", "uid": 1000, "log": [], "cancelled": False, "kind": "extract"}
    with core.JOBS_LOCK:
        core.JOBS[job["id"]] = job

    captured = {}
    old_ts = time.time() - http_server.STALE_TEMP_SECONDS - 600

    def fake_do_extract(inner_job, params):
        outer_stage = job.get("_batch_stage_dir")
        assert outer_stage and os.path.isdir(outer_stage), outer_stage
        # 确认外层 stage 已写入临时日志，确保清扫确实会遍历到它（不是因未登记而漏检）。
        with open(journal_path, encoding="utf-8") as fh:
            assert outer_stage in fh.read().splitlines()
        # 模拟分卷复制完成后目录 mtime 已超过 1 小时，且内层覆盖后又弹出 _stage_dir。
        os.utime(outer_stage, (old_ts, old_ts))
        inner_dir = tempfile.mkdtemp(prefix=".yuzip-stage-", dir=base)
        job["_stage_dir"] = inner_dir
        try:
            http_server.sweep_stale_tempfiles(protect_active=True)
            assert os.path.isdir(outer_stage) and os.path.isfile(params["path"]), "活跃外层暂存被误删"
        finally:
            job.pop("_stage_dir", None)
            shutil.rmtree(inner_dir, ignore_errors=True)

        # 内层提交后 _stage_dir 已弹出，仅剩外层暂存，清扫依然必须保护它。
        http_server.sweep_stale_tempfiles(protect_active=True)
        assert os.path.isdir(outer_stage) and os.path.isfile(params["path"]), "_stage_dir 弹出后外层暂存被误删"
        captured["outer"] = outer_stage
        return {"files": 1, "note": "ok"}

    try:
        with mock.patch.object(http_server, "_allowed_temp_roots", return_value={os.path.realpath(base)}), \
                mock.patch.object(batch, "_check_volume_set", side_effect=lambda parts, uid: [p1, p2]), \
                mock.patch.object(batch._yz_acl, "acl_denied", return_value=False), \
                mock.patch.object(batch._yz_acl, "_check_free_space", return_value=None), \
                mock.patch.object(batch._yz_acl, "_release_space", return_value=None), \
                mock.patch.object(batch._yz_format, "detect_format", return_value="zip"), \
                mock.patch.object(batch._yz_splitstream, "verified_volume_span", return_value=True), \
                mock.patch.object(batch._yz_extract, "do_extract", side_effect=fake_do_extract):
            parts = [(1, (p1,)), (2, (p2,))]
            job["_volume_set"] = (parts, False)
            batch.do_volume_set(job, {"uid": 1000})

        assert captured.get("outer") and not os.path.exists(captured["outer"])
        assert "_batch_stage_dir" not in job and "_stage_dir" not in job
        assert os.path.isfile(p1) and os.path.isfile(p2), "原始分卷不应在未开启清理时删除"
    finally:
        with core.JOBS_LOCK:
            core.JOBS.pop(job["id"], None)
        vault.TEMP_JOURNAL = orig_journal


def main():
    tests = [
        test_sync_slot_uid_mutex_timeout_and_deadline,
        test_sync_slot_queue_wait_preserves_exec_budget,
        test_download_rule_change_keeps_task_retryable,
        test_batch_stage_protected_from_hourly_sweep,
        test_run7z_slot_deadline_cancel_and_reap,
        test_tar_list_pipeline_cleanup_and_rc,
        test_vol_journal_sweep_and_protection,
        test_downloads_unchanged_checked_and_locking,
        test_listing_estimates_and_list_flight,
        test_nosniff_and_origin_unit,
        test_history_maintenance_hourly_journal_sweep,
        test_frontend_download_poll_via_node,
    ]
    for fn in tests:
        fn()
        print("PASS %s" % fn.__name__, flush=True)
    print("ALL %d concurrency tests passed" % len(tests), flush=True)


if __name__ == "__main__":
    main()
