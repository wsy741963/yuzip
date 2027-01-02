#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""提交合并、-aou 重试、格式嗅探、批量 ACL、临时分卷与核心配额修复测试（纯标准库，不依赖原生库与 7z）。"""

import atexit
import builtins
import bz2
import contextlib
import errno
import gzip
import io
import json
import lzma
import os
import re
import shutil
import sys
import tarfile
import tempfile
import threading
import time
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.realpath(os.path.join(HERE, os.pardir))
SRC = os.path.join(ROOT, "src")

_ISOLATED_VAR = tempfile.mkdtemp(prefix="yuzip-fixes-var-")
atexit.register(shutil.rmtree, _ISOLATED_VAR, True)
os.environ["TRIM_PKGVAR"] = _ISOLATED_VAR
os.environ["YUZIP_TEMP_JOURNAL"] = os.path.join(_ISOLATED_VAR, "tempfiles.journal")
os.environ["YUZIP_VAULT"] = os.path.join(_ISOLATED_VAR, "passwords.json")
os.environ["YUZIP_PARALLEL_FILE"] = os.path.join(_ISOLATED_VAR, "parallel.json")
os.environ.pop("TRIM_API_TOKEN", None)
os.environ.pop("YUZIP_DEV_NO_ACL", None)
if SRC not in sys.path:
    sys.path.insert(0, SRC)

from yuzip_server import acl, archive, commit, core, extract  # noqa: E402
from yuzip_server import format as fmt_mod  # noqa: E402
from yuzip_server import pathutil, vault  # noqa: E402
from yuzip_server import config as cfg  # noqa: E402

PASS = []


def check(name, fn):
    fn()
    PASS.append(name)
    print("PASS", name, flush=True)


@contextlib.contextmanager
def work_env():
    """隔离的临时工作目录、独立 TEMP_JOURNAL 与目录授权根缓存。"""
    tmp = tempfile.mkdtemp(prefix="yuzip-fix-")
    work = os.path.realpath(tmp)
    os.makedirs(os.path.join(work, "var"), exist_ok=True)
    env = {
        "TRIM_PKGVAR": os.path.join(work, "var"),
        "TRIM_DATA_ACCESSIBLE_PATHS": "",
        "TRIM_DATA_SHARE_PATHS": "",
    }
    try:
        with contextlib.ExitStack() as stack:
            stack.enter_context(mock.patch.object(
                vault, "TEMP_JOURNAL", os.path.join(work, "var", "tempfiles.journal")))
            stack.enter_context(mock.patch.dict(os.environ, env))
            yield work
    finally:
        commit._active_backups.clear()
        shutil.rmtree(tmp, ignore_errors=True)
        shutil.rmtree(work, ignore_errors=True)


def write_bytes(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as fh:
        fh.write(data)
    return path


def read_bytes(path):
    with open(path, "rb") as fh:
        return fh.read()


def build_inventory(source, final, job=None):
    files, dirs, _size = commit._stage_inventory(source, final, job or {"cancelled": False})
    ordered = {k: files[k] for k in sorted(files)}
    dirs = sorted(dirs, key=lambda p: (p.count(os.sep), p))
    return ordered, dirs


def vol_re_for(root):
    real = os.path.realpath(root)
    alt = "|".join(re.escape(p) for p in sorted({real, real[8:] if real.startswith("/private/") else real}, key=len, reverse=True))
    vol_re = re.compile(r"^(?:" + alt + r")(/|$)")
    vol_root_re = re.compile(r"^(?:" + alt + r")$")
    return mock.patch.object(cfg, "VOL_RE", vol_re), mock.patch.object(cfg, "VOL_ROOT_RE", vol_root_re)


# 1. _merge_stage_into / _commit_stage 正常合并、覆盖、不覆盖与回滚
def test_merge_paths_and_rollback():
    with work_env() as work:
        # 不覆盖合并：同名跳过、新文件落位、暂存目录清理
        final = os.path.join(work, "out_a")
        stage = os.path.join(work, "stage_a")
        write_bytes(os.path.join(final, "keep.txt"), b"old")
        write_bytes(os.path.join(stage, "keep.txt"), b"new")
        write_bytes(os.path.join(stage, "a.txt"), b"aaa")
        write_bytes(os.path.join(stage, "sub", "b.txt"), b"bbb")
        got = commit._commit_stage({"final": final, "root": "r", "single": False}, stage,
                                   {"cancelled": False}, False)
        assert got == (2, 1), got
        assert read_bytes(os.path.join(final, "keep.txt")) == b"old"
        assert read_bytes(os.path.join(final, "a.txt")) == b"aaa"
        assert read_bytes(os.path.join(final, "sub", "b.txt")) == b"bbb"
        assert not os.path.exists(stage)
        assert not [n for n in os.listdir(work) if n.startswith(".yuzip-restore-")]

        # 覆盖成功
        final_b = os.path.join(work, "out_b")
        stage_b = os.path.join(work, "stage_b")
        write_bytes(os.path.join(final_b, "a.txt"), b"old-a")
        write_bytes(os.path.join(stage_b, "a.txt"), b"new-a")
        got = commit._commit_stage({"final": final_b, "root": "r", "single": False}, stage_b,
                                   {"cancelled": False}, True)
        assert got == (1, 0) and read_bytes(os.path.join(final_b, "a.txt")) == b"new-a", got

        # 覆盖提交中途失败：已覆盖的与新建的都回滚，原文件完整恢复
        final_c = os.path.join(work, "out_c")
        stage_c = os.path.join(work, "stage_c")
        write_bytes(os.path.join(final_c, "a.txt"), b"old-a")
        write_bytes(os.path.join(final_c, "z_fail.txt"), b"old-z")
        write_bytes(os.path.join(stage_c, "0_new.txt"), b"brand-new")
        write_bytes(os.path.join(stage_c, "a.txt"), b"new-a")
        write_bytes(os.path.join(stage_c, "z_fail.txt"), b"new-z")
        files, dirs = build_inventory(stage_c, final_c)
        real_open = os.open

        def failing_open(path, flags, *args, **kwargs):
            if os.fspath(path) == os.path.join(final_c, "z_fail.txt") and (flags & os.O_CREAT):
                raise OSError("injected placement failure")
            return real_open(path, flags, *args, **kwargs)

        def link_exdev(src, dst, *args, **kwargs):
            raise OSError(errno.EXDEV, "cross-device")

        with mock.patch.object(commit.os, "link", link_exdev), \
                mock.patch.object(commit.os, "open", failing_open):
            try:
                commit._merge_stage_into(stage_c, final_c, True, {"cancelled": False}, files, dirs)
            except OSError as exc:
                assert "injected placement failure" in str(exc), exc
            else:
                raise AssertionError("预期放置失败抛 OSError")
        assert read_bytes(os.path.join(final_c, "a.txt")) == b"old-a"
        assert read_bytes(os.path.join(final_c, "z_fail.txt")) == b"old-z"
        assert not os.path.lexists(os.path.join(final_c, "0_new.txt"))
        assert not [n for n in os.listdir(work) if n.startswith(".yuzip-restore-")], os.listdir(work)

        # 不覆盖路径回滚：本轮新建已落盘文件被撤回，既有文件不动
        os.unlink(os.path.join(final_c, "z_fail.txt"))
        write_bytes(os.path.join(stage_c, "0_new.txt"), b"brand-new")
        write_bytes(os.path.join(stage_c, "z_fail.txt"), b"new-z")
        files2, dirs2 = build_inventory(stage_c, final_c)
        with mock.patch.object(commit.os, "link", link_exdev), \
                mock.patch.object(commit.os, "open", failing_open):
            try:
                commit._merge_stage_into(stage_c, final_c, False, {"cancelled": False}, files2, dirs2)
            except OSError as exc:
                assert "injected placement failure" in str(exc), exc
            else:
                raise AssertionError("预期不覆盖回滚抛 OSError")
        assert not os.path.lexists(os.path.join(final_c, "0_new.txt"))
        assert read_bytes(os.path.join(final_c, "a.txt")) == b"old-a"
        assert not os.path.lexists(os.path.join(final_c, "z_fail.txt"))


# 2. 提交中途父目录变成指向外部目录的软链接：拒绝写出界、不动外部文件、触发回滚
def test_merge_parent_symlink_toctou():
    with work_env() as work:
        outside = os.path.join(work, "outside")
        write_bytes(os.path.join(outside, "sentinel.txt"), b"outside-keep")

        # A. 落盘循环前父目录被换成软链
        final = os.path.join(work, "final_a")
        stage = os.path.join(work, "stage_a")
        os.makedirs(os.path.join(final, "sub1"), exist_ok=True)
        os.makedirs(os.path.join(final, "sub2"), exist_ok=True)
        write_bytes(os.path.join(stage, "sub1", "f1.txt"), b"new1")
        write_bytes(os.path.join(stage, "sub2", "f2.txt"), b"new2")
        files, dirs = build_inventory(stage, final)
        real_link = os.link
        swapped = {"done": False}

        def link_and_swap(src, dst, *args, **kwargs):
            res = real_link(src, dst, *args, **kwargs)
            if not swapped["done"] and os.path.dirname(dst) == os.path.join(final, "sub1"):
                swapped["done"] = True
                sub2 = os.path.join(final, "sub2")
                os.rename(sub2, sub2 + "_saved")
                os.symlink(outside, sub2)
            return res

        raised = None
        with mock.patch.object(commit.os, "link", link_and_swap):
            try:
                commit._merge_stage_into(stage, final, True, {"cancelled": False}, files, dirs)
            except BaseException as exc:
                raised = exc
        assert isinstance(raised, Exception), "父目录变软链后必须抛异常，实际未抛"
        assert sorted(os.listdir(outside)) == ["sentinel.txt"], os.listdir(outside)
        assert read_bytes(os.path.join(outside, "sentinel.txt")) == b"outside-keep"
        assert not os.path.lexists(os.path.join(final, "sub1", "f1.txt")), "已落盘文件须回滚清除"
        assert not os.path.lexists(os.path.join(outside, "f2.txt"))

        # B. 备份移动循环中父目录被换成软链：不能把外部同名文件 os.replace 移走
        outside_b = os.path.join(work, "outside_b")
        write_bytes(os.path.join(outside_b, "old.txt"), b"outside-original")
        final_b = os.path.join(work, "final_b")
        stage_b = os.path.join(work, "stage_b")
        write_bytes(os.path.join(final_b, "sub1", "old.txt"), b"old1")
        write_bytes(os.path.join(final_b, "sub2", "old.txt"), b"old2")
        write_bytes(os.path.join(stage_b, "sub1", "old.txt"), b"new1")
        write_bytes(os.path.join(stage_b, "sub2", "old.txt"), b"new2")
        files_b, dirs_b = build_inventory(stage_b, final_b)
        real_replace = os.replace
        swapped_b = {"done": False}

        def replace_and_swap(src, dst, *args, **kwargs):
            res = real_replace(src, dst, *args, **kwargs)
            if not swapped_b["done"] and os.fspath(src) == os.path.join(final_b, "sub1", "old.txt"):
                swapped_b["done"] = True
                sub2 = os.path.join(final_b, "sub2")
                os.rename(sub2, sub2 + "_moved")
                os.symlink(outside_b, sub2)
            return res

        raised_b = None
        with mock.patch.object(commit.os, "replace", replace_and_swap):
            try:
                commit._merge_stage_into(stage_b, final_b, True, {"cancelled": False}, files_b, dirs_b)
            except BaseException as exc:
                raised_b = exc
        assert isinstance(raised_b, Exception), "备份阶段父目录变软链必须抛异常"
        assert sorted(os.listdir(outside_b)) == ["old.txt"], os.listdir(outside_b)
        assert read_bytes(os.path.join(outside_b, "old.txt")) == b"outside-original", "外部文件不得被移走"
        assert read_bytes(os.path.join(final_b, "sub1", "old.txt")) == b"old1", "已备份原文件须恢复"
        assert read_bytes(os.path.join(final_b, "sub2_moved", "old.txt")) == b"old2"
        assert not [n for n in os.listdir(os.path.dirname(final_b)) if n.startswith(".yuzip-restore-")]


# 3. os.link / os.replace 抛 EXDEV 时回退复制完成合并（含回滚）
def test_merge_exdev_fallback():
    with work_env() as work:
        for overwrite, want in ((True, True), (False, True)):
            final = os.path.join(work, "final_ex_%s" % overwrite)
            stage = os.path.join(work, "stage_ex_%s" % overwrite)
            write_bytes(os.path.join(final, "a.txt"), b"old-a")
            write_bytes(os.path.join(stage, "a.txt"), b"new-content-a")
            write_bytes(os.path.join(stage, "b.txt"), b"new-b")
            files, dirs = build_inventory(stage, final)
            real_replace = os.replace

            def link_exdev(src, dst, *args, **kwargs):
                raise OSError(errno.EXDEV, "Invalid cross-device link")

            def replace_exdev(src, dst, *args, **kwargs):
                if os.path.dirname(os.path.abspath(src)) != os.path.dirname(os.path.abspath(dst)):
                    raise OSError(errno.EXDEV, "Invalid cross-device link")
                return real_replace(src, dst, *args, **kwargs)

            with mock.patch.object(commit.os, "link", link_exdev), \
                    mock.patch.object(commit.os, "replace", replace_exdev):
                written = commit._merge_stage_into(stage, final, overwrite, {"cancelled": False}, files, dirs)
            assert want and os.path.join(final, "b.txt") in written
            assert read_bytes(os.path.join(final, "a.txt")) == (b"new-content-a" if overwrite else b"old-a")
            assert read_bytes(os.path.join(final, "b.txt")) == b"new-b"
            assert not [n for n in os.listdir(work) if n.startswith(".yuzip-restore-")]

        # EXDEV 环境下失败回滚同样通过复制恢复原件
        final_r = os.path.join(work, "final_ex_rb")
        stage_r = os.path.join(work, "stage_ex_rb")
        write_bytes(os.path.join(final_r, "a.txt"), b"orig-a")
        write_bytes(os.path.join(stage_r, "a.txt"), b"copy-a")
        write_bytes(os.path.join(stage_r, "z_fail.txt"), b"fail-b")
        files_r, dirs_r = build_inventory(stage_r, final_r)
        real_open = os.open

        def fail_open(path, flags, *args, **kwargs):
            if os.fspath(path) == os.path.join(final_r, "z_fail.txt") and (flags & os.O_CREAT):
                raise OSError("injected copy failure")
            return real_open(path, flags, *args, **kwargs)

        def link_exdev2(src, dst, *args, **kwargs):
            raise OSError(errno.EXDEV, "Invalid cross-device link")

        def replace_exdev2(src, dst, *args, **kwargs):
            raise OSError(errno.EXDEV, "Invalid cross-device link")

        with mock.patch.object(commit.os, "link", link_exdev2), \
                mock.patch.object(commit.os, "replace", replace_exdev2), \
                mock.patch.object(commit.os, "open", fail_open):
            try:
                commit._merge_stage_into(stage_r, final_r, True, {"cancelled": False}, files_r, dirs_r)
            except OSError as exc:
                assert "injected copy failure" in str(exc), exc
            else:
                raise AssertionError("预期回滚场景抛 OSError")
        assert read_bytes(os.path.join(final_r, "a.txt")) == b"orig-a", "EXDEV 下回滚应完整恢复原文件内容"
        assert not os.path.lexists(os.path.join(final_r, "z_fail.txt"))
        assert not [n for n in os.listdir(work) if n.startswith(".yuzip-restore-")]


# 4. overwrite=False 时外部并发创建同名文件（os.link 抛 FileExistsError）：不误删、不误报 leftovers
def test_merge_overwrite_false_concurrent():
    with work_env() as work:
        # 子场景 1：并发同名直接跳过，后续文件正常落位
        final = os.path.join(work, "final_c1")
        stage = os.path.join(work, "stage_c1")
        os.makedirs(final, exist_ok=True)
        write_bytes(os.path.join(stage, "race.txt"), b"stage-version")
        write_bytes(os.path.join(stage, "zz_ok.txt"), b"ok-version")
        files, dirs = build_inventory(stage, final)
        real_link = os.link

        def concurrent_link(src, dst, *args, **kwargs):
            if os.fspath(dst) == os.path.join(final, "race.txt"):
                with open(dst, "wb") as fh:
                    fh.write(b"external-created")
                raise FileExistsError(errno.EEXIST, "File exists")
            return real_link(src, dst, *args, **kwargs)

        with mock.patch.object(commit.os, "link", concurrent_link):
            written = commit._merge_stage_into(stage, final, False, {"cancelled": False}, files, dirs)
        assert read_bytes(os.path.join(final, "race.txt")) == b"external-created"
        assert os.path.join(final, "race.txt") not in written
        assert os.path.join(final, "zz_ok.txt") in written

        # 子场景 2：并发同名跳过后，另一文件硬失败触发回滚：不误报 leftovers、不删外部文件
        final2 = os.path.join(work, "final_c2")
        stage2 = os.path.join(work, "stage_c2")
        os.makedirs(final2, exist_ok=True)
        write_bytes(os.path.join(stage2, "a_before.txt"), b"before")
        write_bytes(os.path.join(stage2, "b_race.txt"), b"stage-race")
        write_bytes(os.path.join(stage2, "c_fail.txt"), b"stage-fail")
        files2, dirs2 = build_inventory(stage2, final2)
        real_open = os.open

        def concurrent_link2(src, dst, *args, **kwargs):
            p = os.fspath(dst)
            if p == os.path.join(final2, "b_race.txt"):
                with open(p, "wb") as fh:
                    fh.write(b"external-race-data")
                raise FileExistsError(errno.EEXIST, "File exists")
            raise OSError(errno.EXDEV, "force copy fallback for others")

        def fail_open2(path, flags, *args, **kwargs):
            if os.fspath(path) == os.path.join(final2, "c_fail.txt") and (flags & os.O_CREAT):
                raise OSError("injected hard failure")
            return real_open(path, flags, *args, **kwargs)

        with mock.patch.object(commit.os, "link", concurrent_link2), \
                mock.patch.object(commit.os, "open", fail_open2):
            try:
                commit._merge_stage_into(stage2, final2, False, {"cancelled": False}, files2, dirs2)
            except OSError as exc:
                assert "injected hard failure" in str(exc), "不应误报 leftovers，实际：%r" % exc
            else:
                raise AssertionError("预期 c_fail.txt 失败抛 OSError")
        assert read_bytes(os.path.join(final2, "b_race.txt")) == b"external-race-data"
        assert not os.path.lexists(os.path.join(final2, "a_before.txt"))
        assert not os.path.lexists(os.path.join(final2, "c_fail.txt"))


# 5. _retry_aou_if_skipped：rc2 != 0 / RuntimeError 抛错并清残留；rc2 == 0 正常 retried=True
def test_retry_aou_if_skipped():
    def run_case(behavior):
        with work_env() as work:
            dest = os.path.join(work, "stage")
            os.makedirs(dest, exist_ok=True)
            job = {"id": "aou1", "cancelled": False, "log": []}
            args = ["x", "-aos", "-o" + dest, "--", os.path.join(work, "sample.zip")]

            def fake_run7z(rargs, job=None, stdin_data=None):
                assert "-aou" in rargs and "-aos" not in rargs, rargs
                write_bytes(os.path.join(dest, "partial_bad.bin"), b"half-written")
                if isinstance(behavior, BaseException):
                    raise behavior
                return behavior

            with mock.patch.object(extract._yz_runner, "run7z", fake_run7z):
                try:
                    out = extract._retry_aou_if_skipped(
                        args, job, dest, 3, False, False, None, "first-out", stage=({}, {}))
                except BaseException as exc:
                    return exc, os.listdir(dest)
                return out, os.listdir(dest)

    # rc2 == 0 保留成功语义
    out, leftover = run_case((0, "retry ok output"))
    assert out == ("retry ok output", True, True), out

    # 普通失败 rc2 != 0：抛 RuntimeError 且消息含 rc2、残留被清理
    exc, leftover = run_case((2, "some fatal error"))
    assert isinstance(exc, RuntimeError) and "2" in str(exc), (type(exc), exc)
    assert leftover == [], leftover

    # 数据错误、磁盘满、密码提示各自分类且都抛错不吞
    exc, leftover = run_case((2, "CRC failed : bad.bin"))
    assert isinstance(exc, RuntimeError) and "2" in str(exc) and leftover == [], (exc, leftover)
    exc, leftover = run_case((5, "No space left on device"))
    assert isinstance(exc, extract.ExtractLimitExceeded) and "5" in str(exc) and leftover == [], (exc, leftover)
    exc, leftover = run_case((2, "Wrong password"))
    assert isinstance(exc, extract._yz_http_helpers.PasswordRequired) and leftover == [], (exc, leftover)

    # run7z 抛 RuntimeError：原异常信息透传、不返回 retried=True、残留清理
    exc, leftover = run_case(RuntimeError("7-Zip 处理停滞超时（超过 3600 秒没有任何输出）"))
    assert isinstance(exc, RuntimeError) and "停滞超时" in str(exc), (type(exc), exc)
    assert leftover == [], leftover

    # 不满足重试条件时不触发 run7z
    with mock.patch.object(extract._yz_runner, "run7z", side_effect=AssertionError("不应重试")):
        assert extract._retry_aou_if_skipped(["x", "-aos"], {}, "/tmp", 1, True, False, None, "o") == ("o", False, False)
        assert extract._retry_aou_if_skipped(["x", "-aos"], {}, "/tmp", 0, False, False, None, "o") == ("o", False, False)


# 6. format.is_gzip_tar：原生库异常时纯 Python 回退，有/无原生库结果一致
def _make_tar_payload():
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tf:
        data = b"hello yuzip tar payload" * 16
        info = tarfile.TarInfo("docs/hello.txt")
        info.size = len(data)
        tf.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def test_is_gzip_tar_fallback():
    with work_env() as work:
        tar_bytes = _make_tar_payload()
        plain_bytes = b"plain uncompressed content, not a tar archive header\n" * 32
        cases = []
        for label, comp, ext, inner_fmt in (
                ("gz", gzip.compress, ".gz", "gzip"),
                ("bz2", bz2.compress, ".bz2", "bzip2"),
                ("xz", lzma.compress, ".xz", "xz")):
            p_tar = os.path.join(work, "sample_%s.tar%s" % (label, ext))
            p_plain = os.path.join(work, "sample_plain_%s%s" % (label, ext))
            write_bytes(p_tar, comp(tar_bytes))
            write_bytes(p_plain, comp(plain_bytes))
            cases.append((p_tar, p_plain, inner_fmt))

        def native_ok(path, kind, cap):
            with open(path, "rb") as fh:
                raw = fh.read()
            if kind == 0:
                return gzip.decompress(raw)[:cap]
            if kind == 1:
                return bz2.decompress(raw)[:cap]
            return lzma.decompress(raw)[:cap]

        # 有原生库（stub 正常解码）
        with mock.patch.object(extract, "_native_stream_head", native_ok):
            with fmt_mod._yz_config._CACHE_LOCK:
                fmt_mod._yz_core._FORMAT_CACHE.clear()
            for p_tar, p_plain, inner_fmt in cases:
                assert fmt_mod.is_gzip_tar(p_tar) == "tar", p_tar
                assert fmt_mod.is_gzip_tar(p_plain) == "", p_plain
                assert fmt_mod.detect_format(p_tar) == inner_fmt.replace("gzip", "tar.gz").replace("bzip2", "tar.bz2").replace("xz", "tar.xz")
                assert fmt_mod.detect_format(p_plain) == inner_fmt

        # 无原生库（_native_stream_head 抛异常）结果必须完全一致
        def native_broken(path, kind, cap):
            raise RuntimeError("libyuzip_aes.so unavailable")

        with mock.patch.object(extract, "_native_stream_head", native_broken):
            with fmt_mod._yz_config._CACHE_LOCK:
                fmt_mod._yz_core._FORMAT_CACHE.clear()
            for p_tar, p_plain, inner_fmt in cases:
                assert fmt_mod.is_gzip_tar(p_tar) == "tar", p_tar
                assert fmt_mod.is_gzip_tar(p_plain) == "", p_plain
                assert fmt_mod.detect_format(p_tar) == inner_fmt.replace("gzip", "tar.gz").replace("bzip2", "tar.bz2").replace("xz", "tar.xz")
                assert fmt_mod.detect_format(p_plain) == inner_fmt

        # 非压缩魔数 / 真 IO 失败仍返回 ""
        raw_file = write_bytes(os.path.join(work, "plain.txt"), plain_bytes)
        with mock.patch.object(extract, "_native_stream_head", native_broken):
            assert fmt_mod.is_gzip_tar(raw_file) == ""
            assert fmt_mod.is_gzip_tar(os.path.join(work, "missing.gz")) == ""


# 7. ACL 批量接口：批量 RPC + 缓存命中 + 未返回拒绝 + 授权根边界 + 异常回退 fail-closed
def test_acl_batch_and_boundaries():
    with work_env() as work:
        root = os.path.join(work, "volroot")
        allowed_root = os.path.join(root, "allowed")
        outside_root = os.path.join(root, "outside")
        os.makedirs(allowed_root, exist_ok=True)
        os.makedirs(outside_root, exist_ok=True)
        p_a = write_bytes(os.path.join(allowed_root, "a.txt"), b"12345")
        p_b = write_bytes(os.path.join(allowed_root, "b_denied.txt"), b"1234567890")
        sub_ok = os.path.join(allowed_root, "sub_ok")
        os.makedirs(sub_ok, exist_ok=True)
        write_bytes(os.path.join(sub_ok, "s.txt"), b"abc")
        sub_secret = os.path.join(allowed_root, "sub_secret")
        os.makedirs(sub_secret, exist_ok=True)
        write_bytes(os.path.join(sub_secret, "secret.bin"), b"x" * 5000)
        missing_p = os.path.join(allowed_root, "not_returned.txt")
        outside_file = os.path.join(outside_root, "out.txt")
        write_bytes(outside_file, b"outside")

        uid = "778899"
        calls = []

        def fake_trim(method, data):
            if method == "trim.file.getSharedAccessibleFolders":
                return {"paths": [allowed_root]}
            if method == "trim.file.getUserAccessibleFolders":
                return {"paths": []}
            assert method == "trim.file.checkUserACL", method
            calls.append(data["path"])
            p_arg = data["path"]
            if isinstance(p_arg, list):
                out = []
                for p in p_arg:
                    if p == missing_p:
                        continue  # 模拟网关漏返回该路径
                    out.append({
                        "path": p,
                        "readable": p not in (p_b, sub_secret),
                        "writable": True,
                        "deletable": False,
                    })
                return out
            # 单路径字符串请求
            return [{
                "path": p_arg,
                "readable": p_arg not in (p_b, sub_secret, missing_p),
                "writable": True,
                "deletable": False,
            }]

        vol1, vol2 = vol_re_for(root)
        env = {"TRIM_API_TOKEN": "batch-test-token", "YUZIP_DEV_NO_ACL": ""}
        with mock.patch.dict(os.environ, env, clear=False), \
                mock.patch.object(acl, "_trim_file", fake_trim), \
                mock.patch.dict(acl._SHARED_SLOT[1], {}, clear=True), \
                mock.patch.dict(acl._GRANT_SLOTS[int(uid) % len(acl._GRANT_SLOTS)][1], {}, clear=True), \
                vol1, vol2:
            os.environ.pop("YUZIP_DEV_NO_ACL", None)
            with acl._ACL_CACHE_LOCK:
                acl._ACL_CACHE.clear()

            res = acl.check_acl_batch([p_a, p_b, missing_p], uid, "read")
            assert res == {p_a: True, p_b: False, missing_p: False}, res
            assert len(calls) == 2 and isinstance(calls[0], list) and len(calls[0]) == 3 and calls[1] == missing_p, calls

            # 漏返回项经单条核验后写缓存，再次查询全部命中缓存、不再发 RPC
            res2 = acl.check_acl_batch([p_a, p_b, missing_p], uid, "read")
            assert res2 == res and len(calls) == 2, (res2, calls)
            assert acl.check_acl(missing_p, uid, "read") is False and len(calls) == 2

            # acl_denied：边界内可读放行、边界内拒绝拒绝、边界外即使缓存为 True 也拒绝
            assert acl.acl_denied(p_a, uid, "read") is False
            assert acl.acl_denied(p_b, uid, "read") is True
            acl._acl_cache_store(("read", outside_file, uid), True)
            assert acl.acl_denied(outside_file, uid, "read") is True, "授权根边界不得被批量缓存绕过"
            assert acl.acl_denied(outside_root, uid, "read") is True

            # browse_dirs：批量预热后仍走 acl_denied，无权限项不返回，目录字段正确，JSON 结构兼容
            calls.clear()
            browsed = pathutil.browse_dirs(allowed_root, uid, offset=0, limit=0)
            assert browsed["ok"] is True and browsed["path"] == os.path.realpath(allowed_root)
            by_name = {e["name"]: e for e in browsed["entries"]}
            assert set(by_name) == {"a.txt", "sub_ok", "sub_secret"} or set(by_name) == {"a.txt", "sub_ok"}, by_name
            assert "b_denied.txt" not in by_name
            assert "sub_secret" not in by_name, "无读权限子目录不应出现在浏览结果"
            assert by_name["a.txt"]["dir"] is False and by_name["sub_ok"]["dir"] is True
            assert all(set(e) == {"name", "path", "dir"} for e in browsed["entries"])
            batch_calls = [c for c in calls if isinstance(c, list)]
            assert batch_calls and all(isinstance(c, list) for c in calls if c != browsed["path"]), calls
            single_for_children = [c for c in calls if isinstance(c, str) and os.path.dirname(c) == os.path.realpath(allowed_root)]
            assert single_for_children == [], ("子项不应发单条 RPC", single_for_children)
            n_after = len(calls)
            pathutil.browse_dirs(allowed_root, uid, offset=0, limit=0)
            assert len(calls) == n_after, "第二次浏览应全部命中缓存"

            # stat_sources：无权子目录不计入大小/文件数也不深入
            st = pathutil.stat_sources([allowed_root], uid)[0]
            # a.txt(5) + b_denied.txt(10) + sub_ok/s.txt(3)；sub_secret 下 5000 字节不计入
            assert st["files"] == 3 and st["size"] == 18 and st["dir"] is True and st["error"] == "", st
            st_out = pathutil.stat_sources([outside_root], uid)[0]
            assert st_out["files"] == 0 and st_out["size"] == 0 and st_out["error"], st_out

        # 回退逐条 check_acl：批量接口抛 _UnsupportedScope 时回退单路径，单路径也失败则 fail-closed
        fb_calls = []

        def fallback_trim(method, data):
            p_arg = data["path"]
            fb_calls.append(p_arg)
            if isinstance(p_arg, list):
                raise acl._UnsupportedScope("array unsupported")
            return [{"path": p_arg, "readable": True}]

        env2 = {"TRIM_API_TOKEN": "fallback-token", "YUZIP_DEV_NO_ACL": ""}
        with mock.patch.dict(os.environ, env2, clear=False), \
                mock.patch.object(acl, "_trim_file", fallback_trim), \
                mock.patch.dict(acl._SHARED_SLOT[1], {}, clear=True), \
                mock.patch.dict(acl._GRANT_SLOTS[int(uid) % len(acl._GRANT_SLOTS)][1], {}, clear=True):
            os.environ.pop("YUZIP_DEV_NO_ACL", None)
            with acl._ACL_CACHE_LOCK:
                acl._ACL_CACHE.clear()
            got = acl.check_acl_batch(["/vol1/r/p1", "/vol1/r/p2"], uid, "read")
            assert got == {"/vol1/r/p1": True, "/vol1/r/p2": True}, got
            assert isinstance(fb_calls[0], list) and fb_calls[1:] == ["/vol1/r/p1", "/vol1/r/p2"], fb_calls

        def fail_all_trim(method, data):
            raise ValueError("gateway unreachable")

        with mock.patch.dict(os.environ, env2, clear=False), \
                mock.patch.object(acl, "_trim_file", fail_all_trim):
            with acl._ACL_CACHE_LOCK:
                acl._ACL_CACHE.clear()
            got_fail = acl.check_acl_batch(["/vol1/r/x", "/vol1/r/y"], uid, "read")
            assert got_fail == {"/vol1/r/x": False, "/vol1/r/y": False}, got_fail


# 8. archive.py 覆盖临时分卷：失败/异常残留与 journal 清理、成功后分卷改名与销账
def test_archive_temp_volumes():
    with work_env() as work:
        src_file = write_bytes(os.path.join(work, "src", "input.bin"), b"payload" * 128)
        out_dir = os.path.join(work, "out")
        os.makedirs(out_dir, exist_ok=True)
        final_out = os.path.join(out_dir, "pkg.7z")
        write_bytes(final_out, b"OLD-MAIN")
        write_bytes(final_out + ".001", b"OLD-VOL1")
        journal_path = os.path.join(work, "var", "tempfiles.journal")

        vol1, vol2 = vol_re_for(work)
        job = {"id": "archtest01", "cancelled": False, "log": [], "progress": 0, "tempfiles": []}
        params = {
            "sources": [src_file], "fmt": "7z", "output": final_out, "volume": "1k",
            "overwrite": True, "autoRename": False, "uid": "1000",
        }

        def journal_lines():
            if not os.path.exists(journal_path):
                return []
            with open(journal_path, "r", encoding="utf-8") as fh:
                return [ln.strip() for ln in fh if ln.strip()]

        # 失败且 _drop_partial 被旁路（测试 do_archive finally 兜底）时仍清理所有分卷与 journal
        def fake_run7z_fail(args, job=None, stdin_data=None):
            out_tmp = args[args.index("--") + 1]
            write_bytes(out_tmp + ".001", b"part1")
            write_bytes(out_tmp + ".002", b"part2")
            return 1, "compressed error"

        with vol1, vol2, mock.patch.object(acl, "acl_denied", return_value=False), \
                mock.patch.object(archive._yz_runner, "run7z", fake_run7z_fail), \
                mock.patch.object(extract, "_drop_partial", lambda *a, **k: None):
            try:
                archive.do_archive(job, params)
            except RuntimeError:
                pass
            else:
                raise AssertionError("压缩退出码非 0 应抛 RuntimeError")

        assert sorted(os.listdir(out_dir)) == ["pkg.7z", "pkg.7z.001"], os.listdir(out_dir)
        assert read_bytes(final_out) == b"OLD-MAIN" and read_bytes(final_out + ".001") == b"OLD-VOL1"
        assert not [p for p in journal_lines() if ".YuZip-over-" in p], journal_lines()
        assert not [p for p in job.get("tempfiles", []) if ".YuZip-over-" in p], job.get("tempfiles")

        # 成功：临时分卷全部改名到正式分卷，journal 无残留临时项
        def fake_run7z_ok(args, job=None, stdin_data=None):
            out_tmp = args[args.index("--") + 1]
            write_bytes(out_tmp + ".001", b"NEW-VOL1")
            write_bytes(out_tmp + ".002", b"NEW-VOL2")
            return 0, "ok"

        job2 = {"id": "archtest02", "cancelled": False, "log": [], "progress": 0, "tempfiles": []}
        with vol1, vol2, mock.patch.object(acl, "acl_denied", return_value=False), \
                mock.patch.object(archive._yz_runner, "run7z", fake_run7z_ok):
            result = archive.do_archive(job2, dict(params))
        assert result["output"] == os.path.realpath(final_out) or result["output"] == final_out, result
        assert not os.path.exists(final_out)
        assert read_bytes(final_out + ".001") == b"NEW-VOL1" and read_bytes(final_out + ".002") == b"NEW-VOL2"
        assert sorted(n for n in os.listdir(out_dir) if n.startswith(".YuZip")) == []
        assert not [p for p in journal_lines() if ".YuZip-over-" in p], journal_lines()
        assert not [p for p in job2.get("tempfiles", []) if ".YuZip-over-" in p]


def test_archive_promote_crash_recovery_index():
    with work_env() as work, mock.patch.object(acl, "acl_denied", return_value=False):
        out_dir = os.path.join(work, "out")
        final = write_bytes(os.path.join(out_dir, "pkg.zip"), b"OLD-MAIN")
        write_bytes(final + ".001", b"OLD-VOL")
        temp = write_bytes(os.path.join(out_dir, "new.zip"), b"NEW-MAIN")
        write_bytes(temp + ".001", b"NEW-VOL")
        real_replace = os.replace

        def crash_on_promote(src, dst):
            if dst == final:
                raise SystemExit("模拟替换正式文件前断电")
            return real_replace(src, dst)

        with mock.patch.object(archive.os, "replace", side_effect=crash_on_promote):
            try:
                archive._promote_output(temp, final, uid="1000")
            except SystemExit:
                pass
            else:
                raise AssertionError("模拟断电应中断替换")
        assert not os.path.exists(final), "旧文件应先被移入恢复目录而非丢失"
        commit._active_backups.clear()
        rows = commit.recoveries("1000")
        assert len(rows) == 1 and rows[0]["count"] == 2, rows
        restored = commit.restore("1000", rows[0]["id"])
        assert len(restored) == 2 and read_bytes(final) == b"OLD-MAIN", (restored, final)
        assert read_bytes(final + ".001") == b"OLD-VOL"
        assert not commit.recoveries("1000")

        # 正常替换不残留恢复目录或索引。
        temp2 = write_bytes(os.path.join(out_dir, "new2.zip"), b"NEWER")
        archive._promote_output(temp2, final, uid="1000")
        assert read_bytes(final) == b"NEWER"
        assert not [n for n in os.listdir(out_dir) if n.startswith(".yuzip-restore-")]
        assert not commit.recoveries("1000")


def test_promote_rmtree_failure_keeps_recovery_index():
    real_rmtree = shutil.rmtree

    def rmtree_fail_backup(path, *args, **kwargs):
        if os.path.basename(os.fspath(path)).startswith(".yuzip-restore-"):
            raise OSError("injected backup cleanup failure")
        return real_rmtree(path, *args, **kwargs)

    with work_env() as work, mock.patch.object(acl, "acl_denied", return_value=False):
        # 正常清理：成功与回滚后索引销除、无备份目录残留。
        out_clean = os.path.join(work, "out_clean")
        final_clean = write_bytes(os.path.join(out_clean, "pkg.zip"), b"CLEAN-OLD")
        temp_clean = write_bytes(os.path.join(out_clean, "new.zip"), b"CLEAN-NEW")
        archive._promote_output(temp_clean, final_clean, uid="1000")
        assert read_bytes(final_clean) == b"CLEAN-NEW"
        assert not commit.recoveries("1000") and not os.listdir(commit._registry())

        out_rb_clean = os.path.join(work, "out_rb_clean")
        final_rbc = write_bytes(os.path.join(out_rb_clean, "pkg.zip"), b"CLEAN-RB")
        temp_rbc = write_bytes(os.path.join(out_rb_clean, "new.zip"), b"CLEAN-RB-NEW")
        real_replace = os.replace

        def fail_temp_replace(src, dst):
            if os.fspath(src) in (temp_rbc, temp_rb):
                raise OSError("injected promote failure")
            return real_replace(src, dst)

        temp_rb = write_bytes(os.path.join(out_clean, "unused.zip"), b"unused")
        with mock.patch.object(archive.os, "replace", side_effect=fail_temp_replace):
            try:
                archive._promote_output(temp_rbc, final_rbc, uid="1000")
            except RuntimeError:
                pass
            else:
                raise AssertionError("提升失败应抛 RuntimeError")
        assert read_bytes(final_rbc) == b"CLEAN-RB"
        assert not os.listdir(commit._registry())
        assert not [n for n in os.listdir(out_rb_clean) if n.startswith(".yuzip-restore-")]

        # 成功分支：rmtree 抛 OSError 时不抛错、正式文件已更新，恢复索引保留且恢复列表可见。
        out_dir = os.path.join(work, "out_ok")
        final = write_bytes(os.path.join(out_dir, "pkg.zip"), b"OLD-OK")
        temp = write_bytes(os.path.join(out_dir, "new.zip"), b"NEW-OK")
        with mock.patch.object(archive.shutil, "rmtree", side_effect=rmtree_fail_backup), \
                mock.patch.object(archive._yz_http_helpers, "log") as mock_log:
            got = archive._promote_output(temp, final, uid="1000")
        assert got == final and read_bytes(final) == b"NEW-OK"
        assert mock_log.called, "清理失败应记日志"
        rows = commit.recoveries("1000")
        assert len(rows) == 1 and rows[0]["count"] == 1, rows
        assert os.listdir(commit._registry()) == [rows[0]["id"]]
        backup_dirs = [n for n in os.listdir(out_dir) if n.startswith(".yuzip-restore-")]
        assert len(backup_dirs) == 1, backup_dirs

        # 备份本就不存在（FileNotFoundError）视为已清理：索引正常销除。
        real_rmtree(os.path.join(out_dir, backup_dirs[0]))
        with mock.patch.object(archive.shutil, "rmtree", side_effect=FileNotFoundError()):
            temp_fnf = write_bytes(os.path.join(out_dir, "fnf.zip"), b"FNF-NEW")
            archive._promote_output(temp_fnf, final, uid="1000")
        assert os.listdir(commit._registry()) == [rows[0]["id"]], "本次新索引应销除，仅保留前次未清理旧索引"
        commit._end_recovery(rows[0]["id"], keep=False)
        assert not os.listdir(commit._registry())

        # 回滚成功分支：提升失败且回滚成功，rmtree 抛 OSError 时保留原异常与恢复索引文件。
        out_rb = os.path.join(work, "out_rb")
        final_rb = write_bytes(os.path.join(out_rb, "pkg.zip"), b"OLD-RB")
        temp_rb = write_bytes(os.path.join(out_rb, "new.zip"), b"NEW-RB")
        with mock.patch.object(archive.os, "replace", side_effect=fail_temp_replace), \
                mock.patch.object(archive.shutil, "rmtree", side_effect=rmtree_fail_backup), \
                mock.patch.object(archive._yz_http_helpers, "log") as mock_rb_log:
            try:
                archive._promote_output(temp_rb, final_rb, uid="1000")
            except RuntimeError as exc:
                assert "替换正式文件名失败" in str(exc), exc
            else:
                raise AssertionError("提升失败应抛原 RuntimeError，而非 rmtree 的 OSError")
        assert mock_rb_log.called, "回滚清理失败也应记日志"
        assert read_bytes(final_rb) == b"OLD-RB", "回滚后原文件内容须恢复"
        rb_keys = os.listdir(commit._registry())
        assert len(rb_keys) == 1, rb_keys
        assert [n for n in os.listdir(out_rb) if n.startswith(".yuzip-restore-")], "回滚备份目录未清理时须保留"
        commit._end_recovery(rb_keys[0], keep=False)


def test_precheck_slot_busy_and_browse_pagination():
    with work_env() as work, mock.patch.object(acl, "acl_denied", return_value=False):
        @contextlib.contextmanager
        def busy_slot(*args, **kwargs):
            raise jobs.SyncSlotBusyError("同步请求等待并发槽位超时，请稍后重试")
            yield

        from yuzip_server import jobs
        with mock.patch.object(jobs, "sync_slot", busy_slot):
            try:
                extract.precheck_batch(["/vol1/a.zip"], uid="1000")
            except jobs.SyncSlotBusyError:
                pass
            else:
                raise AssertionError("同步槽排队超时不应被吞成单包预检结果")

        folder = os.path.join(work, "browse")
        write_bytes(os.path.join(folder, "b.txt"), b"b")
        write_bytes(os.path.join(folder, "a.txt"), b"a")
        with mock.patch.object(cfg, "VOL_RE", re.compile(r"^/")), \
                mock.patch.object(cfg, "VOL_ROOT_RE", re.compile(r"^/")):
            real_scandir = pathutil.os.scandir
            calls = []

            def counting_scandir(p):
                calls.append(p)
                return real_scandir(p)

            with mock.patch.object(pathutil.os, "scandir", side_effect=counting_scandir):
                try:
                    pathutil.browse_dirs(folder, "1000", offset=5, limit=0)
                except ValueError as exc:
                    assert "无效的目录分页参数" in str(exc), exc
                else:
                    raise AssertionError("非法分页参数应抛 ValueError")
                assert calls == [], ("非法分页参数不应扫描目录", calls)
            page1 = pathutil.browse_dirs(folder, "1000", offset=0, limit=1)
            assert [e["name"] for e in page1["entries"]] == ["a.txt"] and page1.get("next") == 1, page1
            page2 = pathutil.browse_dirs(folder, "1000", offset=1, limit=1)
            assert [e["name"] for e in page2["entries"]] == ["b.txt"] and "next" not in page2, page2


# 9. core.available_mb cgroup v2/v1/纯 meminfo mock 与 set_parallel 并发一致性
def test_core_memory_and_parallel_lock():
    real_open = builtins.open
    saved_cache = core._MEM_CACHE
    try:
        def run_avail(table):
            def fake_open(path, mode="r", *args, **kwargs):
                if path not in table:
                    raise AssertionError("mock 只认特定路径: %r" % path)
                return io.StringIO(table[path])
            with mock.patch.object(core, "_MEM_CACHE", None), mock.patch("builtins.open", fake_open):
                return core.available_mb()

        mb = 1024 * 1024
        meminfo = "MemTotal: 9999999 kB\nMemAvailable: %d kB\n" % (2048 * 1024)
        # v2：max - current = 512 - 128 = 384MB，与 meminfo 2048MB 取小
        got = run_avail({
            "/proc/meminfo": meminfo,
            "/sys/fs/cgroup/memory.max": "%d\n" % (512 * mb),
            "/sys/fs/cgroup/memory.current": "%d\n" % (128 * mb),
        })
        assert got == 384, got
        # v2 memory.max = max 时回退 v1（limit 1GB - usage 256MB = 768MB）
        got = run_avail({
            "/proc/meminfo": meminfo,
            "/sys/fs/cgroup/memory.max": "max\n",
            "/sys/fs/cgroup/memory/memory.limit_in_bytes": "%d\n" % (1024 * mb),
            "/sys/fs/cgroup/memory/memory.usage_in_bytes": "%d\n" % (256 * mb),
        })
        assert got == 768, got
        # v2/v1 均未限额（v1 默认 2^62 哨兵）时回退纯 meminfo；mock 对其他路径抛 AssertionError 也不炸
        got = run_avail({
            "/proc/meminfo": meminfo,
            "/sys/fs/cgroup/memory.max": "max\n",
            "/sys/fs/cgroup/memory/memory.limit_in_bytes": str(1 << 62) + "\n",
        })
        assert got == 2048, got
        # mock 只提供 /proc/meminfo、其余路径直接抛异常时也回退 meminfo
        got = run_avail({"/proc/meminfo": meminfo})
        assert got == 2048, got
        # meminfo 也取不到时返回 None 而不是抛异常
        assert run_avail({}) is None

        # set_parallel 多线程并发设置后缓存与磁盘一致，无临时文件残留
        pfile = os.path.join(tempfile.gettempdir(), "yuzip-par-test-%d.json" % os.getpid())
        try:
            with mock.patch.object(core, "PARALLEL_FILE", pfile), mock.patch.object(core, "_PARALLEL_CACHE", None):
                threads = [threading.Thread(target=core.set_parallel, args=(i % 16 + 1,)) for i in range(24)]
                for t in threads:
                    t.start()
                for t in threads:
                    t.join(5)
                cached = core._PARALLEL_CACHE
                with real_open(pfile, "r", encoding="utf-8") as fh:
                    on_disk = json.load(fh)["max"]
                assert cached == on_disk, (cached, on_disk)
                core._PARALLEL_CACHE = None
                assert core.get_parallel() == cached
            leftovers = [n for n in os.listdir(os.path.dirname(pfile)) if n.startswith(".YuZip-parallel-")]
            assert leftovers == [], leftovers
        finally:
            if os.path.exists(pfile):
                os.unlink(pfile)
    finally:
        core._MEM_CACHE = saved_cache


# 10. 同步槽截止时间检查与 precheck_batch 传 uid 契约
def test_extract_sync_slot_contract():
    with work_env() as work:
        job = {"id": "j-slot", "cancelled": False, "log": []}
        prev_deadline = getattr(cfg.SLOT_TLS, "deadline", None)
        had_deadline = hasattr(cfg.SLOT_TLS, "deadline")
        try:
            cfg.SLOT_TLS.deadline = time.monotonic() - 5
            with mock.patch.object(extract, "_extract_once", side_effect=AssertionError("超时后不应再解压")):
                try:
                    extract._extract_with_auto_password(job, {"path": "/vol1/a.zip", "password": ""}, {})
                except TimeoutError as exc:
                    assert "超时" in str(exc)
                else:
                    raise AssertionError("过期 deadline 应抛 TimeoutError")

            cand = [{"password": "p1", "encoding": "utf-8", "source": "vault"}]
            with mock.patch.object(extract._yz_settings, "auto_password_enabled", return_value=True), \
                    mock.patch.object(extract._yz_settings, "_retry_passwords", return_value=cand), \
                    mock.patch.object(extract, "_extract_attempt_trial", side_effect=AssertionError("超时候选不应起 7z")):
                try:
                    extract._retry_extract_password(job, {"path": "/vol1/a.zip"}, {}, False, "/vol1/a.zip", "1001", RuntimeError("pw"), None)
                except TimeoutError as exc:
                    assert "超时" in str(exc)
                else:
                    raise AssertionError("候选循环前过期 deadline 应抛 TimeoutError")
        finally:
            if had_deadline:
                cfg.SLOT_TLS.deadline = prev_deadline
            elif hasattr(cfg.SLOT_TLS, "deadline"):
                delattr(cfg.SLOT_TLS, "deadline")

        seen = {}

        @contextlib.contextmanager
        def fake_sync_slot(cancel=None, timeout=None, uid=None):
            seen.update(cancel=cancel, timeout=timeout, uid=uid)
            yield

        with mock.patch.object(extract._yz_jobs, "sync_slot", fake_sync_slot), \
                mock.patch.object(extract._yz_jobs, "ephemeral_job", return_value={"id": "e1", "log": [], "tempfiles": []}), \
                mock.patch.object(extract._yz_settings, "auto_list_with_password", return_value={}):
            res = extract.precheck_batch(["/vol1/a.zip"], uid="4321")
        assert seen.get("uid") == "4321" and seen.get("timeout") == 30, seen
        assert res["results"][0]["path"] == "/vol1/a.zip"


def test_stat_sources_acl_batch_and_transient():
    with work_env() as work:
        sroot = os.path.join(work, "tree")
        os.makedirs(sroot, exist_ok=True)
        with open(os.path.join(sroot, "top.txt"), "wb") as fh:
            fh.write(b"12345")
        for i in range(250):
            d = os.path.join(sroot, "d%03d" % i)
            os.makedirs(d, exist_ok=True)
            with open(os.path.join(d, "f.bin"), "wb") as fh:
                fh.write(b"0123456789")
        deny_dir = os.path.join(sroot, "sub_denied")
        os.makedirs(deny_dir, exist_ok=True)
        with open(os.path.join(deny_dir, "secret.bin"), "wb") as fh:
            fh.write(b"z" * 999)

        uid = "778899"
        batch_calls = []
        single_calls = []
        fail_err = {"flag": False}
        err_dir = os.path.join(sroot, "sub_err")

        def fake_trim(method, data):
            assert method == "trim.file.checkUserACL"
            p = data["path"]
            is_list = isinstance(p, list)
            all_p = p if is_list else [p]
            if fail_err["flag"] and any(x == err_dir or x.startswith(err_dir + os.sep) for x in all_p):
                raise OSError("simulated ACL gateway timeout")
            if is_list:
                batch_calls.append(len(all_p))
                return [{"path": x, "readable": not (x == deny_dir or x.startswith(deny_dir + os.sep)),
                         "writable": False} for x in all_p]
            single_calls.append(all_p[0])
            return {"path": all_p[0],
                    "readable": not (all_p[0] == deny_dir or all_p[0].startswith(deny_dir + os.sep)),
                    "writable": False}

        def clear_cache():
            with acl._ACL_CACHE_LOCK:
                for k in list(acl._ACL_CACHE):
                    if len(k) >= 3 and k[2] == uid:
                        acl._ACL_CACHE.pop(k, None)

        with mock.patch.dict(os.environ, {"TRIM_API_TOKEN": "tok", "YUZIP_DEV_NO_ACL": "0"}), \
                mock.patch.object(pathutil, "safe_path", side_effect=lambda p, must_exist=True: os.path.realpath(p)), \
                mock.patch.object(acl, "_within_authorized", return_value=True), \
                mock.patch.object(acl, "_trim_file", side_effect=fake_trim):
            # 场景1：251 个子目录里只有明确拒绝的 sub_denied（显式 ACL False），不得误报统计异常，且单条 RPC 接近 0。
            clear_cache()
            item1 = pathutil.stat_sources([sroot], uid)[0]
            assert item1["files"] == 251 and item1["size"] == 2505, item1
            assert item1["error"] == "", item1
            assert len(batch_calls) == 3 and all(n <= 100 for n in batch_calls), batch_calls
            assert len(single_calls) <= 1, ("子目录未批量预热，单条 RPC 过多", len(single_calls))

            # 场景2：新增 sub_err，其 ACL 网关查询异常（超时）而非明确拒绝：结果跳过该目录，但必须标注部分统计。
            os.makedirs(err_dir, exist_ok=True)
            with open(os.path.join(err_dir, "lost.bin"), "wb") as fh:
                fh.write(b"q" * 888)
            batch_calls.clear()
            single_calls.clear()
            fail_err["flag"] = True
            clear_cache()
            item2 = pathutil.stat_sources([sroot], uid)[0]
            assert item2["files"] == 251 and item2["size"] == 2505, item2
            assert "权限查询异常" in item2["error"], item2


def main():
    tests = [
        ("merge normal/overwrite/non-overwrite and rollback", test_merge_paths_and_rollback),
        ("merge parent symlink TOCTOU rejected and rolled back", test_merge_parent_symlink_toctou),
        ("merge EXDEV copy fallback and rollback", test_merge_exdev_fallback),
        ("merge overwrite=False concurrent create no false leftovers", test_merge_overwrite_false_concurrent),
        ("-aou retry errors raised instead of retried=True", test_retry_aou_if_skipped),
        ("is_gzip_tar python fallback matches native", test_is_gzip_tar_fallback),
        ("ACL batch cache/fail-closed/authorized root boundary", test_acl_batch_and_boundaries),
        ("archive overwrite temp volumes cleanup and journal", test_archive_temp_volumes),
        ("archive promote crash recovery index", test_archive_promote_crash_recovery_index),
        ("archive promote rmtree failure keeps recovery index", test_promote_rmtree_failure_keeps_recovery_index),
        ("core available_mb cgroup and set_parallel lock", test_core_memory_and_parallel_lock),
        ("extract sync_slot uid and SLOT_TLS deadline", test_extract_sync_slot_contract),
        ("stat_sources subdir ACL batch prewarm and transient partial error", test_stat_sources_acl_batch_and_transient),
        ("precheck slot busy propagates and browse pagination prevalidated", test_precheck_slot_busy_and_browse_pagination),
    ]
    for name, fn in tests:
        check(name, fn)
    print("\nALL %d commit/fix tests passed" % len(PASS))
    return 0


if __name__ == "__main__":
    sys.exit(main())
