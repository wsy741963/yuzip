#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""优先级后端修复回归：目录选择解压、预览冲突/路径规范化、默认输出目录、管理员头信任、
输出名占用释放、重试校验与格式缓存键。

运行：python3 -B tools/test_priority_backend.py
"""
import ast
import atexit
import collections
import contextlib
import io
import json
import lzma
import os
import shutil
import sys
import tarfile
import tempfile
import threading
import time
import types
import zipfile
from unittest import mock

sys.dont_write_bytecode = True
os.environ["PYTHONDONTWRITEBYTECODE"] = "1"

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SRC_DIR = os.path.join(REPO_ROOT, "src")
TMP_ROOT = tempfile.mkdtemp(prefix="yuzip-priority-backend-")
TMP_ROOT = os.path.realpath(TMP_ROOT)
APPDEST = os.path.join(TMP_ROOT, "appdest")
PKGVAR = os.path.join(TMP_ROOT, "pkgvar")
os.makedirs(APPDEST, mode=0o700)
os.makedirs(PKGVAR, mode=0o700)

for _key, _val in (
    ("TRIM_APPDEST", APPDEST),
    ("TRIM_PKGVAR", PKGVAR),
    ("YUZIP_VAULT", os.path.join(PKGVAR, "passwords.json")),
    ("YUZIP_SETTINGS_FILE", os.path.join(PKGVAR, "settings.json")),
    ("YUZIP_TEMP_JOURNAL", os.path.join(PKGVAR, "tempfiles.journal")),
    ("YUZIP_PARALLEL_FILE", os.path.join(PKGVAR, "parallel.json")),
    ("YUZIP_DEV_NO_ACL", "1"),
):
    os.environ[_key] = _val
for _key in ("TRIM_API_TOKEN", "YUZIP_ADMIN_UIDS", "YUZIP_PARALLEL_ADMINS", "YUZIP_TRUST_ISADMIN_HEADER"):
    os.environ.pop(_key, None)
sys.path.insert(0, SRC_DIR)


def _cleanup_tmp():
    shutil.rmtree(TMP_ROOT, ignore_errors=True)


atexit.register(_cleanup_tmp)

from yuzip_server import (archive, core, downloads, extract, format as format_mod,  # noqa: E402
                         http_server, jobs, listing, nested, pathutil, splitstream)


def _raises(exc_type, fn, needle=None):
    try:
        fn()
    except exc_type as exc:
        if needle is not None and needle not in str(exc):
            raise AssertionError("异常文案 %r 应含 %r" % (str(exc), needle))
        return exc
    raise AssertionError("应抛 %s，实际未抛" % exc_type.__name__)


def _make_plain_zip(path):
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("folder/a.txt", b"a")
        zf.writestr("folder/sub/b.txt", b"b")
        zf.writestr("other/c.txt", b"c")


def test_member_matches_wanted():
    wanted = {listing._normalize_member_path("folder")}
    assert extract._member_matches_wanted("folder/a.txt", wanted)
    assert extract._member_matches_wanted("folder/sub/b.txt", wanted)
    assert extract._member_matches_wanted("folder\\a.txt", wanted)
    assert not extract._member_matches_wanted("folder2/a.txt", wanted)
    assert not extract._member_matches_wanted("other/a.txt", wanted)
    file_wanted = {listing._normalize_member_path("folder/a.txt")}
    assert extract._member_matches_wanted("folder/a.txt", file_wanted)
    assert extract._member_matches_wanted("folder\\a.txt", file_wanted)
    assert not extract._member_matches_wanted("folder/a.txt.bak", file_wanted)
    assert not extract._member_matches_wanted("", file_wanted)


def test_extract_zip_aes_directory_selection():
    work = os.path.join(TMP_ROOT, "aes-select")
    os.makedirs(work)
    zpath = os.path.join(work, "sample.zip")
    _make_plain_zip(zpath)
    calls = []

    def fake_extract(job, path, zi, target, overwrite, limit_state, name, chunk,
                     guard_lock, stop, verify_only=False, part_list=None):
        calls.append(name)
        os.makedirs(os.path.dirname(target), exist_ok=True)
        with open(target, "wb") as fh:
            fh.write(b"x")

    def run(members):
        calls.clear()
        dest = os.path.join(work, "out")
        job = jobs.ephemeral_job("extract")
        with mock.patch.object(extract, "_extract_plain_zip_member", fake_extract), \
                mock.patch.object(extract, "_native_zip_parts", lambda p: []), \
                mock.patch.object(extract, "_native_part_list", lambda parts: None):
            return extract.extract_zip_aes(job, zpath, dest, "", "utf-8",
                                           members=members, overwrite=True), list(calls)

    (count, skipped), names = run(["folder"])
    assert count == 2 and skipped == 0, (count, skipped)
    assert sorted(names) == ["folder/a.txt", "folder/sub/b.txt"], names

    (count, _), names = run(["folder/a.txt"])
    assert count == 1 and names == ["folder/a.txt"], names

    (count, _), names = run(["folder\\a.txt"])
    assert count == 1 and names == ["folder/a.txt"], names

    (count, _), names = run(["other"])
    assert count == 1 and names == ["other/c.txt"], names

    # 非匹配成员不写出，且不能把 "folder" 误当成 "folder2" 前缀。
    dest = os.path.join(work, "nomatch")
    job = jobs.ephemeral_job("extract")
    with mock.patch.object(extract, "_extract_plain_zip_member", fake_extract), \
            mock.patch.object(extract, "_native_zip_parts", lambda p: []), \
            mock.patch.object(extract, "_native_part_list", lambda parts: None):
        _raises(RuntimeError, lambda: extract.extract_zip_aes(
            job, zpath, dest, "", "utf-8", members=["missing"], overwrite=True),
            "没有匹配到选中的文件")


def _entries(*names):
    return [{"Path": n, "Size": "1", "Folder": ""} for n in names]


def test_preview_overwrite_directory_and_file_selection():
    work = os.path.join(TMP_ROOT, "preview")
    os.makedirs(work)
    archive_path = os.path.join(work, "arc.zip")
    with open(archive_path, "wb") as fh:
        fh.write(b"PK\x03\x04")
    out = os.path.join(work, "out")

    def fake_safe(path, must_exist=False):
        norm = os.path.normpath(path)
        if must_exist and not os.path.exists(norm):
            raise ValueError("路径不存在: %s" % path)
        return os.path.realpath(norm)

    # 单顶层目录布局：目标为 out/folder，成员路径在目标内去掉首层目录。
    target = os.path.join(out, "folder")
    os.makedirs(os.path.join(target, "sub"))
    for rel in ("a.txt", "sub/b.txt"):
        with open(os.path.join(target, rel), "wb") as fh:
            fh.write(b"x")
    entries = _entries("folder/a.txt", "folder/sub/b.txt", "folder/c.txt")
    with mock.patch.object(extract._yz_pathutil, "safe_path", fake_safe):
        got = extract.preview_overwrite(
            {"path": archive_path, "dest": out, "members": ["folder"]}, entries, "1000")
        assert got["target"] == target, got
        assert got["count"] == 2, got
        assert sorted(got["paths"]) == [os.path.join(target, "a.txt"),
                                        os.path.join(target, "sub/b.txt")], got
        got_file = extract.preview_overwrite(
            {"path": archive_path, "dest": out, "members": ["folder/a.txt"]}, entries, "1000")
        assert got_file["count"] == 1, got_file
        assert got_file["paths"] == [os.path.join(target, "a.txt")], got_file
        got_none = extract.preview_overwrite(
            {"path": archive_path, "dest": out, "members": ["other"]}, entries, "1000")
        assert got_none["count"] == 0 and not got_none["paths"], got_none

    # 多顶层目录布局：成员路径保留完整相对路径，验证排除/非匹配。
    target2 = os.path.join(out, "arc")
    for rel in ("folder/a.txt", "other/x.txt"):
        os.makedirs(os.path.dirname(os.path.join(target2, rel)), exist_ok=True)
        with open(os.path.join(target2, rel), "wb") as fh:
            fh.write(b"x")
    entries2 = _entries("folder/a.txt", "other/x.txt")
    with mock.patch.object(extract._yz_pathutil, "safe_path", fake_safe):
        got = extract.preview_overwrite(
            {"path": archive_path, "dest": out, "members": ["folder"]}, entries2, "1000")
        assert got["target"] == target2, got
        assert got["count"] == 1 and got["paths"] == [os.path.join(target2, "folder/a.txt")], got
        got_other = extract.preview_overwrite(
            {"path": archive_path, "dest": out, "members": ["other"]}, entries2, "1000")
        assert got_other["count"] == 1 and got_other["paths"] == [os.path.join(target2, "other/x.txt")], got_other
        got_bad = extract.preview_overwrite(
            {"path": archive_path, "dest": out, "members": ["folder2"]}, entries2, "1000")
        assert got_bad["count"] == 0, got_bad


def test_preview_overwrite_normalizes_path():
    work = os.path.join(TMP_ROOT, "preview-norm")
    os.makedirs(work)
    out = os.path.join(work, "out")
    os.makedirs(out)
    real_archive = os.path.join(work, "real.zip")
    with open(real_archive, "wb") as fh:
        fh.write(b"PK\x03\x04")
    link = os.path.join(work, "link.zip")
    os.symlink(real_archive, link)

    def fake_safe(path, must_exist=False):
        norm = os.path.normpath(path)
        if must_exist and not os.path.exists(norm):
            raise ValueError("路径不存在: %s" % path)
        return os.path.realpath(norm)

    entries = _entries("a.txt", "b.txt")
    target = os.path.join(out, "real")
    os.makedirs(target)
    with open(os.path.join(target, "a.txt"), "wb") as fh:
        fh.write(b"x")

    with mock.patch.object(extract._yz_pathutil, "safe_path", side_effect=fake_safe) as safe:
        got = extract.preview_overwrite(
            {"path": link, "dest": out, "members": []}, entries, "1000")
        assert got["target"] == target, got
        assert got["count"] == 1, got
        # data["path"] 必须先经 safe_path(must_exist=True) 规范化，不能直接用原始符号链接名。
        assert safe.call_args_list[0] == mock.call(link, must_exist=True), safe.call_args_list
        # ".." 路径同样先规范化。
        dotdot = os.path.join(work, "out", "..", "real.zip")
        got2 = extract.preview_overwrite(
            {"path": dotdot, "dest": out, "members": []}, entries, "1000")
        assert got2["target"] == target, got2
        # 未传 dest：默认容器走 default_dest_dir，传入的是规范化后的压缩包路径。
        with mock.patch.object(extract._yz_pathutil, "default_dest_dir",
                               side_effect=lambda p, u: out) as default_dest:
            got3 = extract.preview_overwrite(
                {"path": link, "members": []}, entries, "1000")
            assert got3["target"] == target, got3
            assert default_dest.call_args == mock.call(os.path.realpath(real_archive), "1000"), \
                default_dest.call_args

    with mock.patch.object(extract._yz_pathutil, "safe_path", fake_safe):
        _raises(ValueError, lambda: extract.preview_overwrite(
            {"path": os.path.join(work, "missing.zip"), "dest": out}, entries, "1000"),
            "路径不存在")


def test_default_dest_dir():
    with mock.patch.object(pathutil.os.path, "isdir", lambda p: p == "/vol1/1000"):
        assert pathutil.default_dest_dir("/vol1/a.zip", "1000") == "/vol1/1000"
        assert pathutil.default_dest_dir("/vol1/a.zip", "001000") == "/vol1/1000"
        assert pathutil.default_dest_dir("/vol1/dir/a.zip", "1000") == "/vol1/dir"
        assert pathutil.default_dest_dir("/vol2/dir/a.zip", "bad") == "/vol2/dir"
        _raises(ValueError, lambda: pathutil.default_dest_dir("/vol1/a.zip", "1001"), "手动选择")
        _raises(ValueError, lambda: pathutil.default_dest_dir("/vol1/a.zip", "abc"), "手动选择")
        _raises(ValueError, lambda: pathutil.default_dest_dir("/vol1/a.zip", None), "手动选择")
    # 静态核对默认目标调用点。
    with open(os.path.join(SRC_DIR, "yuzip_server", "extract.py"), encoding="utf-8") as fh:
        assert "_yz_pathutil.safe_path(_yz_pathutil.default_dest_dir(path, uid))" in fh.read()
    with open(os.path.join(SRC_DIR, "yuzip_server", "downloads.py"), encoding="utf-8") as fh:
        assert 'dest = rule["dest"] or pathutil.default_dest_dir(path, uid)' in fh.read()


def _fake_handler(uid="1234", isadmin=None):
    headers = {}
    if uid is not None:
        headers["X-Trim-Userid"] = uid
    if isadmin is not None:
        headers["X-Trim-Isadmin"] = isadmin
    return types.SimpleNamespace(headers=headers)


def test_download_default_dest_sync():
    uid = 1000
    path = "/vol1/a.zip"
    user_dest = "/vol1/1000"
    prefs_rule = {"id": 1, "enabled": True, "dest": "", "providers": ["fnos"], "source": "/vol1"}
    live_prefs = {"deleteOriginal": False, "defaultPolicy": "rename", "defaultThreads": 1}

    # 1) _queue_download：rule dest 为空时初始 dest 与锁内 live 规则复核都调用 default_dest_dir，口径一致。
    state = {"submitted": [], "delivered": [], "dedupPaths": {}}
    disk = {"rules": [dict(prefs_rule)], "submitted": [], "delivered": [], "dedupPaths": {}}

    def fake_new_job(*_args):
        core.JOBS["jid-dl"] = {}
        return "jid-dl"

    with mock.patch.object(downloads.pathutil, "default_dest_dir",
                           side_effect=lambda p, u: user_dest) as default_dest, \
            mock.patch.object(downloads, "verify_download",
                              return_value=("id", path, 1, 2, 3)) as verify, \
            mock.patch.object(downloads, "_effective_settings", return_value=live_prefs), \
            mock.patch.object(downloads, "_locked_downloads",
                              side_effect=lambda *a, **k: contextlib.nullcontext()), \
            mock.patch.object(downloads, "_load_downloads", return_value=disk), \
            mock.patch.object(downloads, "_save_downloads", return_value=None), \
            mock.patch.object(downloads, "_record_dedup", return_value=None), \
            mock.patch.object(http_server, "_reserve", return_value=True), \
            mock.patch.object(http_server, "_release_admission", return_value=None), \
            mock.patch.object(jobs, "new_job", fake_new_job), \
            mock.patch.object(jobs, "submit_job", return_value=None), \
            mock.patch.dict(core.JOBS, {}, clear=True):
        ok = downloads._queue_download(uid, dict(prefs_rule), state, path, 5,
                                       dict(live_prefs), "task1", "fnos")
        assert ok is True
        assert default_dest.call_count == 2, "初始与锁内复核都应调用 default_dest_dir"
        assert default_dest.call_args_list == [mock.call(path, uid), mock.call(path, uid)]
        assert verify.call_args[0][1] == user_dest

    # 2) _history_preview：dest 为空时调用 default_dest_dir 计算目标，位置在 try 内。
    with open(os.path.join(SRC_DIR, "yuzip_server", "downloads.py"), encoding="utf-8") as fh:
        src = fh.read()
    tree = ast.parse(src)
    fn_node = next(n for n in tree.body
                   if isinstance(n, ast.FunctionDef) and n.name == "_history_preview")
    in_try = False
    for try_node in (n for n in ast.walk(fn_node) if isinstance(n, ast.Try)):
        for stmt in try_node.body:
            for assign in [x for x in ast.walk(stmt) if isinstance(x, ast.Assign)]:
                if any(isinstance(t, ast.Name) and t.id == "dest" for t in assign.targets):
                    if "default_dest_dir" in ast.dump(assign.value):
                        in_try = True
    assert in_try, "default_dest_dir 计算 dest 必须位于 _history_preview 的 try 块内"

    hp_rule = dict(prefs_rule, id=7, source="/vol1", recursive=True)
    with contextlib.ExitStack() as stack:
        for cm in (
            mock.patch.object(downloads, "_check_provider", return_value=None),
            mock.patch.object(downloads, "_validate_directories", return_value=None),
            mock.patch.object(downloads.sources, "scan", return_value={"k1": {"name": "a.zip"}}),
            mock.patch.object(downloads.sources, "is_seeding", return_value=False),
            mock.patch.object(downloads.sources, "single_volume_groups", return_value=({}, {})),
            mock.patch.object(downloads.sources, "completed_files", return_value=[(path, 5)]),
            mock.patch.object(downloads, "_download_matches", return_value=True),
            mock.patch.object(downloads, "_history_policy_text", return_value="policy"),
        ):
            stack.enter_context(cm)
        # 无用户目录时 default_dest_dir 抛错被 try 捕获，不会打断整轮预览。
        with mock.patch.object(downloads.pathutil, "default_dest_dir",
                               side_effect=ValueError("请手动选择")), \
                mock.patch.object(downloads, "verify_download") as verify2:
            res = downloads._history_preview(uid, {"submitted": [], "delivered": []}, dict(hp_rule))
            assert res["candidates"] == [], "无可用默认目录时该候选应跳过"
            verify2.assert_not_called()
        # 有用户目录时按 default_dest_dir 返回值做校验并生成候选。
        with mock.patch.object(downloads.pathutil, "default_dest_dir",
                               return_value=user_dest) as default_dir, \
                mock.patch.object(downloads, "verify_download",
                                  return_value=("id", path, 1, 2, 3)) as verify3:
            res_ok = downloads._history_preview(uid, {"submitted": [], "delivered": []}, dict(hp_rule))
            assert default_dir.call_args == mock.call(path, uid), default_dir.call_args
            assert verify3.call_args[0][1] == user_dest, verify3.call_args
            assert len(res_ok["candidates"]) == 1, res_ok


def test_admin_header_trust_conditions():
    with mock.patch.dict(os.environ, {}, clear=False):
        os.environ.pop("YUZIP_TRUST_ISADMIN_HEADER", None)
        with mock.patch.object(http_server._yz_config, "SOCKET_MODE", 0o600):
            assert http_server._request_is_admin(_fake_handler("1234", "true")) is True
        with mock.patch.object(http_server._yz_config, "SOCKET_MODE", 0o644):
            assert http_server._request_is_admin(_fake_handler("1234", "true")) is False
            assert http_server._request_is_admin(_fake_handler("0", "false")) is True
            os.environ["YUZIP_TRUST_ISADMIN_HEADER"] = "1"
            assert http_server._request_is_admin(_fake_handler("1234", "true")) is True
            os.environ["YUZIP_TRUST_ISADMIN_HEADER"] = "0"
            assert http_server._request_is_admin(_fake_handler("1234", "true")) is False
            os.environ["YUZIP_TRUST_ISADMIN_HEADER"] = "yes"
            assert http_server._request_is_admin(_fake_handler("1234", "true")) is False
            os.environ.pop("YUZIP_TRUST_ISADMIN_HEADER", None)
        with mock.patch.object(http_server._yz_config, "SOCKET_MODE", 0o600):
            os.environ["YUZIP_TRUST_ISADMIN_HEADER"] = "0"
            assert http_server._request_is_admin(_fake_handler("1234", "true")) is False
            os.environ.pop("YUZIP_TRUST_ISADMIN_HEADER", None)
            assert http_server._request_is_admin(_fake_handler("1234", "true")) is True


def test_resolve_out_conflict_claim_release():
    work = os.path.join(TMP_ROOT, "archive-claim")
    os.makedirs(work)
    out = os.path.join(work, "a.zip")
    saved = set(archive._CLAIMED_OUTPUTS)
    archive._CLAIMED_OUTPUTS.clear()
    try:
        # job=None 且不存在同名：返回原名且不遗留占用。
        got, note = archive._resolve_out_conflict(out, False, False, None)
        assert got == out and note == "", (got, note)
        assert os.path.realpath(out) not in archive._CLAIMED_OUTPUTS

        # job=None 且自动重命名：占用后立即释放。
        got, _ = archive._resolve_out_conflict(out, False, True, None)
        assert got == out
        assert os.path.realpath(out) not in archive._CLAIMED_OUTPUTS

        with open(out, "wb") as fh:
            fh.write(b"x")

        # job=None 非覆盖已存在：报错且不遗留占用。
        _raises(ValueError, lambda: archive._resolve_out_conflict(out, False, False, None), "输出文件已存在")
        assert os.path.realpath(out) not in archive._CLAIMED_OUTPUTS

        # job=None 覆盖已存在：返回原名且不遗留占用。
        got, _ = archive._resolve_out_conflict(out, True, False, None)
        assert got == out
        assert os.path.realpath(out) not in archive._CLAIMED_OUTPUTS

        # job=None 自动重命名已存在：顺延命名并释放。
        got, note = archive._resolve_out_conflict(out, False, True, None)
        assert got != out and "另存为" in note, (got, note)
        assert os.path.realpath(got) not in archive._CLAIMED_OUTPUTS

        # job 存在时保留占用，并发任务仍被拒绝。
        job1 = {}
        got, _ = archive._resolve_out_conflict(out, True, False, job1)
        assert got == out and job1.get("_claim") == os.path.realpath(out), job1
        _raises(ValueError, lambda: archive._resolve_out_conflict(out, True, False, {}),
                "正在被另一个任务写入")
        assert os.path.realpath(out) in archive._CLAIMED_OUTPUTS
        archive._release_claim(job1["_claim"])
        assert os.path.realpath(out) not in archive._CLAIMED_OUTPUTS

        # 非覆盖路径：job 存在时也保留占用，后续任务被拒。
        out2 = os.path.join(work, "b.zip")
        job2 = {}
        got, _ = archive._resolve_out_conflict(out2, False, False, job2)
        assert got == out2 and job2.get("_claim") == os.path.realpath(out2)
        _raises(ValueError, lambda: archive._resolve_out_conflict(out2, False, False, None),
                "正在被另一个任务写入")
        _raises(ValueError, lambda: archive._resolve_out_conflict(out2, True, False, {}),
                "正在被另一个任务写入")
        assert os.path.realpath(out2) in archive._CLAIMED_OUTPUTS
        archive._release_claim(job2["_claim"])
    finally:
        archive._CLAIMED_OUTPUTS.clear()
        archive._CLAIMED_OUTPUTS.update(saved)


def test_retry_nested_validates_result():
    identity = ("/tmp/nested.zip", 1, 2, 3, 4)
    base_parent = {"uid": "1000", "done": True, "_nested_retry": {"tok": identity}}

    def make_parent(result):
        parent = dict(base_parent, _nested_retry={"tok": identity})
        parent["result"] = result
        return parent

    for result, needle in (
        ("bad", "任务结果异常"),
        (None, "任务结果异常"),
        ([], "任务结果异常"),
        ({"nestedDetails": "bad"}, "内层包记录异常"),
        ({"nestedDetails": None}, "内层包记录异常"),
        ({"nestedDetails": [{"token": "tok"}, "x"]}, "内层包记录异常"),
    ):
        parent = make_parent(result)
        with mock.patch.dict(core.JOBS, {"jid": parent}, clear=True):
            _raises(ValueError, lambda: nested.retry_nested("jid", "tok", "1000"), needle)
            assert "tok" in parent["_nested_retry"], "校验失败不应消费重试令牌"

    parent = make_parent({"nestedDetails": [{"token": "tok", "name": "a"}, {"token": "other"}]})

    def fake_new_job(*_args):
        core.JOBS["new1"] = {}
        return "new1"

    with mock.patch.dict(core.JOBS, {"jid": parent}, clear=True), \
            mock.patch.object(nested, "_validate_retry_file", lambda *a: None), \
            mock.patch.object(nested._yz_settings, "get_settings", lambda uid: {}), \
            mock.patch.object(nested._yz_jobs, "new_job", fake_new_job), \
            mock.patch.object(nested._yz_jobs, "submit_job", lambda *a: None):
        new_id = nested.retry_nested("jid", "tok", "1000")
        assert new_id == "new1"
        details = parent["result"]["nestedDetails"]
        assert details[0]["token"] is None and details[1]["token"] == "other", details
        assert "tok" not in parent["_nested_retry"]


def _stat(ino, ctime=10, dev=1, size=5, mtime=7):
    return types.SimpleNamespace(st_size=size, st_mtime_ns=mtime,
                                 st_dev=dev, st_ino=ino, st_ctime_ns=ctime)


def test_retry_nested_rechecks_snapshot_in_lock():
    identity = ("/tmp/nested.zip", 1, 2, 3, 4)

    def register_job(jid):
        core.JOBS[jid] = {}
        return jid

    # 模拟锁外校验期间另一个 token 已并发提交并写入新快照：第二次加锁必须重读，不能覆盖前者的清理结果。
    parent = {
        "uid": "1000", "done": True,
        "_nested_retry": {"tok-a": identity, "tok-b": identity},
        "result": {"nestedDetails": [{"token": "tok-a"}, {"token": "tok-b"}]},
    }

    def other_token_committed(_identity, _uid):
        with core.JOBS_LOCK:
            parent["_nested_retry"].pop("tok-b", None)
            parent["result"] = dict(parent["result"], nestedDetails=[
                dict(item, token=None) if item.get("token") == "tok-b" else item
                for item in parent["result"]["nestedDetails"]], extra="kept")

    with mock.patch.object(nested, "_validate_retry_file", side_effect=other_token_committed), \
            mock.patch.object(nested._yz_settings, "get_settings", lambda uid: {}), \
            mock.patch.object(nested._yz_jobs, "new_job",
                              side_effect=lambda *a: register_job("jid-a")), \
            mock.patch.object(nested._yz_jobs, "submit_job", lambda *a: None), \
            mock.patch.dict(core.JOBS, {"jid": parent}, clear=True):
        assert nested.retry_nested("jid", "tok-a", "1000") == "jid-a"
        assert parent["result"].get("extra") == "kept", parent["result"]
        assert all(item["token"] is None for item in parent["result"]["nestedDetails"]), \
            "tok-b 已清理的快照不能被 tok-a 的旧快照覆盖"

    # 模拟第二把锁内重读时发现快照已被并发改坏：抛 ValueError 且不消费 token。
    def corrupt_result(_identity, _uid):
        parent["result"]["nestedDetails"] = "broken"

    parent = {
        "uid": "1000", "done": True,
        "_nested_retry": {"tok-a": identity},
        "result": {"nestedDetails": [{"token": "tok-a"}]},
    }
    with mock.patch.dict(core.JOBS, {"jid": parent}, clear=True), \
            mock.patch.object(nested, "_validate_retry_file", side_effect=corrupt_result):
        _raises(ValueError, lambda: nested.retry_nested("jid", "tok-a", "1000"), "内层包记录异常")
        assert "tok-a" in parent["_nested_retry"], "锁内二次校验失败不应消费 token"


def test_detect_format_cache_key_identity():
    calls = []

    def fake_uncached(path):
        calls.append(path)
        return "fmt%d" % len(calls)

    with mock.patch.dict(core._FORMAT_CACHE, {}, clear=True), \
            mock.patch.object(format_mod, "_detect_format_uncached", fake_uncached):
        path = os.path.join(TMP_ROOT, "cache-format.bin")
        stats = [_stat(1), _stat(1), _stat(2), _stat(2, ctime=11), _stat(2, ctime=11, dev=2)]
        with mock.patch.object(format_mod.os, "stat", side_effect=stats):
            assert format_mod.detect_format(path) == "fmt1"
            assert format_mod.detect_format(path) == "fmt1"
            assert format_mod.detect_format(path) == "fmt2"  # inode 变化
            assert format_mod.detect_format(path) == "fmt3"  # ctime 变化
            assert format_mod.detect_format(path) == "fmt4"  # dev 变化
        assert len(calls) == 4, calls


def test_prefix_offset_cache_key_identity():
    calls = []

    def compute(path):
        calls.append(path)
        return len(calls)

    cache = collections.OrderedDict()
    with mock.patch.object(splitstream.os, "stat",
                           side_effect=[_stat(1), _stat(1), _stat(2), _stat(2, ctime=11),
                                        _stat(2, ctime=11, dev=2)]):
        assert splitstream._cached_prefix_offset("/tmp/p.bin", cache, 8, compute) == 1
        assert splitstream._cached_prefix_offset("/tmp/p.bin", cache, 8, compute) == 1
        assert splitstream._cached_prefix_offset("/tmp/p.bin", cache, 8, compute) == 2
        assert splitstream._cached_prefix_offset("/tmp/p.bin", cache, 8, compute) == 3
        assert splitstream._cached_prefix_offset("/tmp/p.bin", cache, 8, compute) == 4
    assert len(calls) == 4, calls


class _FakeHTTPHandler:
    def __init__(self):
        self.headers = {}
        self._yz_responded = False
        self.wfile = io.BytesIO()
        self.code = None

    def send_response(self, code, *args, **kwargs):
        self.code = code

    def send_header(self, *args, **kwargs):
        pass

    def end_headers(self):
        pass


class _DummyBatch:
    def __init__(self, uid, ids, prefs):
        self.uid, self.ids, self.prefs = uid, ids, prefs


@contextlib.contextmanager
def _idem_env():
    created = []
    counter = {"n": 0}

    def fake_new_job(kind, title, uid, params):
        counter["n"] += 1
        jid = "job-%d" % counter["n"]
        created.append({"id": jid, "kind": kind, "title": title, "uid": uid, "params": dict(params)})
        core.JOBS[jid] = {}
        return jid

    with mock.patch.dict(core.JOBS, {}, clear=True), \
            mock.patch.dict(http_server._submit_idem, {}, clear=True), \
            mock.patch.object(http_server._yz_jobs, "new_job", side_effect=fake_new_job), \
            mock.patch.object(http_server._yz_jobs, "submit_job", lambda *a, **k: None), \
            mock.patch.object(http_server._yz_settings, "get_settings", lambda uid: {}), \
            mock.patch.object(http_server._yz_batch, "ExtractionBatch", _DummyBatch), \
            mock.patch.object(http_server._yz_listing, "_resolve_selection", lambda data, uid: None):
        yield created


def _post_json(path, data, uid="1000"):
    h = _FakeHTTPHandler()
    http_server._dispatch_create_post(h, path, data, uid, http_server.Handler._dispatch)
    raw = h.wfile.getvalue()
    return h.code, (json.loads(raw.decode("utf-8")) if raw else None)


def test_submit_idempotency_single_and_batch():
    with _idem_env() as created:
        data = {"path": "/vol1/a.zip", "uid": 1000, "title": "t", "clientRequestId": "req-12345678"}
        code, body = _post_json("/api/extract", data)
        assert code == 202 and body == {"ok": True, "id": "job-1"}, (code, body)
        assert len(created) == 1 and "clientRequestId" not in created[0]["params"], created
        # 同 id 同 payload 重放只返回原任务，不新建
        code2, body2 = _post_json("/api/extract", dict(data))
        assert code2 == 202 and body2 == body and len(created) == 1, (code2, body2)
        # 同 id 不同 payload 回 409
        code3, body3 = _post_json("/api/extract", dict(data, path="/vol1/b.zip"))
        assert code3 == 409 and body3.get("ok") is False and "clientRequestId" in body3.get("error", ""), (code3, body3)
        assert len(created) == 1
        # 不同 uid 同 id 互不影响
        code4, body4 = _post_json("/api/extract", dict(data, uid=1001), uid="1001")
        assert code4 == 202 and body4["id"] == "job-2" and len(created) == 2, (code4, body4)
        # 非目标接口不受幂等逻辑影响
        seen = []

        def fake_dispatch(h, p, d, u):
            seen.append((p, dict(d)))
            http_server._yz_http_helpers.json_response(h, 200, {"ok": True})

        h = _FakeHTTPHandler()
        http_server._dispatch_create_post(h, "/api/list", {"clientRequestId": "bad"}, "1000", fake_dispatch)
        assert seen and seen[0][0] == "/api/list", seen
        assert json.loads(h.wfile.getvalue().decode("utf-8")) == {"ok": True}

        # 批量：同 id 重放只建一批，子任务 params 不带 clientRequestId
        bdata = {"paths": ["/vol1/a.zip", "/vol1/b.zip"], "uid": 1000, "clientRequestId": "batch-12345678"}
        bcode, bbody = _post_json("/api/batch-extract", bdata)
        assert bcode == 202 and bbody["ok"] is True and bbody["count"] == 2 and len(bbody["ids"]) == 2, (bcode, bbody)
        assert len(created) == 4 and all("clientRequestId" not in c["params"] for c in created), created
        bcode2, bbody2 = _post_json("/api/batch-extract", dict(bdata))
        assert bcode2 == 202 and bbody2 == bbody and len(created) == 4, (bcode2, bbody2)


def test_submit_idempotency_invalid_and_failed_cleanup():
    with _idem_env() as created:
        for bad in ("short", "a" * 81, "bad id!", "bad/id", "12345678\n", 12345678, None, ""):
            code, body = _post_json("/api/extract", {"path": "/vol1/a.zip", "uid": 1000, "clientRequestId": bad})
            assert code == 400 and body["ok"] is False, (bad, code, body)
        assert created == [] and not http_server._submit_idem, created
        # 校验失败（400）不留下缓存占位，随后同 id 合法请求可以正常创建
        bad_batch = {"paths": [], "uid": 1000, "clientRequestId": "batch-12345678"}
        code, body = _post_json("/api/batch-extract", bad_batch)
        assert code == 400, (code, body)
        assert not http_server._submit_idem, dict(http_server._submit_idem)
        good = {"paths": ["/vol1/a.zip"], "uid": 1000, "clientRequestId": "batch-12345678"}
        code, body = _post_json("/api/batch-extract", good)
        assert code == 202 and len(created) == 1, (code, body)
        # dispatch 抛异常也清理占位
        h = _FakeHTTPHandler()

        def boom(*_a):
            raise RuntimeError("boom")

        _raises(RuntimeError, lambda: http_server._dispatch_create_post(
            h, "/api/extract", {"path": "/vol1/x.zip", "uid": 1000, "clientRequestId": "raise-12345678"},
            "1000", boom))
        assert ("1000", "raise-12345678") not in http_server._submit_idem
        code, body = _post_json("/api/extract", {"path": "/vol1/x.zip", "uid": 1000,
                                                "clientRequestId": "raise-12345678"})
        assert code == 202 and len(created) == 2, (code, body)


def test_submit_idempotency_concurrent_and_wait_timeout():
    with _idem_env() as created:
        gate, entered = threading.Event(), threading.Event()
        real_new_job = http_server._yz_jobs.new_job

        def slow_new_job(*a, **k):
            entered.set()
            gate.wait(2)
            return real_new_job(*a, **k)

        results = []

        def worker():
            h = _FakeHTTPHandler()
            http_server._dispatch_create_post(
                h, "/api/extract", {"path": "/vol1/a.zip", "uid": 1000, "clientRequestId": "conc-12345678"},
                "1000", http_server.Handler._dispatch)
            results.append((h.code, json.loads(h.wfile.getvalue().decode("utf-8"))))

        with mock.patch.object(http_server._yz_jobs, "new_job", side_effect=slow_new_job):
            t1 = threading.Thread(target=worker)
            t1.start()
            assert entered.wait(2)
            t2 = threading.Thread(target=worker)
            t2.start()
            time.sleep(0.05)
            gate.set()
            t1.join(5)
            t2.join(5)
        assert len(created) == 1, created
        assert len(results) == 2 and all(c == 202 for c, _ in results), results
        assert results[0][1] == results[1][1], results

    # 等待首个请求超时返回 503；首个请求完成后重放仍可拿回同一结果
    with _idem_env() as created:
        gate, entered = threading.Event(), threading.Event()
        real_new_job = http_server._yz_jobs.new_job

        def slow_new_job(*a, **k):
            entered.set()
            gate.wait(2)
            return real_new_job(*a, **k)

        out = {}

        def first():
            h = _FakeHTTPHandler()
            http_server._dispatch_create_post(
                h, "/api/extract", {"path": "/vol1/a.zip", "uid": 1000, "clientRequestId": "wait-12345678"},
                "1000", http_server.Handler._dispatch)
            out["first"] = (h.code, json.loads(h.wfile.getvalue().decode("utf-8")))

        with mock.patch.object(http_server._yz_jobs, "new_job", side_effect=slow_new_job), \
                mock.patch.object(http_server, "_SUBMIT_IDEM_WAIT", 0.05):
            t = threading.Thread(target=first)
            t.start()
            assert entered.wait(2)
            code, body = _post_json("/api/extract", {"path": "/vol1/a.zip", "uid": 1000,
                                                     "clientRequestId": "wait-12345678"})
            assert code == 503 and body["ok"] is False, (code, body)
            gate.set()
            t.join(5)
        assert out["first"][0] == 202 and len(created) == 1, out
        code2, body2 = _post_json("/api/extract", {"path": "/vol1/a.zip", "uid": 1000,
                                                   "clientRequestId": "wait-12345678"})
        assert code2 == 202 and body2 == out["first"][1], (code2, body2)


def test_xz_probe_memlimit_and_bounded_fallback():
    work = os.path.join(TMP_ROOT, "xz-probe")
    os.makedirs(work)
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tf:
        payload = b"hello yuzip tar payload" * 40
        info = tarfile.TarInfo("a.txt")
        info.size = len(payload)
        tf.addfile(info, io.BytesIO(payload))
    tar_bytes = buf.getvalue()
    xz_tar = os.path.join(work, "a.tar.xz")
    with open(xz_tar, "wb") as fh:
        fh.write(lzma.compress(tar_bytes, format=lzma.FORMAT_XZ))
    xz_plain = os.path.join(work, "b.xz")
    with open(xz_plain, "wb") as fh:
        fh.write(lzma.compress(b"plain xz content, not a tar" * 40, format=lzma.FORMAT_XZ))

    calls = []
    real_dec = lzma.LZMADecompressor

    def spy(*args, **kwargs):
        calls.append((args, kwargs))
        return real_dec(*args, **kwargs)

    with mock.patch.object(extract.lzma, "LZMADecompressor", side_effect=spy):
        assert format_mod.is_gzip_tar(xz_tar) == "tar"
        assert format_mod.is_gzip_tar(xz_plain) == ""
    assert calls and all(kw.get("memlimit") == extract._XZ_PROBE_MEMLIMIT for _, kw in calls), calls
    assert all(kw.get("format") == lzma.FORMAT_XZ for _, kw in calls), calls
    assert extract._XZ_PROBE_MEMLIMIT == 256 * 1024 * 1024

    # _native_stream_head 的 kind=2 委托有界 helper，不触碰原生库
    with mock.patch.object(extract, "_require_native_lib", side_effect=AssertionError("不应调用原生库")):
        assert extract._native_stream_head(xz_tar, 2, 512) == tar_bytes[:512]

    # 解码异常不外抛：is_gzip_tar 返回空串，回退路径也返回 None 而非无界 lzma.open
    class Broken:
        def __init__(self, *a, **k):
            pass

        def decompress(self, *a, **k):
            raise lzma.LZMAError("corrupt xz")

    with mock.patch.object(extract.lzma, "LZMADecompressor", Broken):
        assert format_mod.is_gzip_tar(xz_tar) == ""
        assert format_mod._fallback_stream_head(xz_tar, 2, 512) is None


def main():
    tests = [
        test_member_matches_wanted,
        test_extract_zip_aes_directory_selection,
        test_preview_overwrite_directory_and_file_selection,
        test_preview_overwrite_normalizes_path,
        test_default_dest_dir,
        test_download_default_dest_sync,
        test_admin_header_trust_conditions,
        test_resolve_out_conflict_claim_release,
        test_retry_nested_validates_result,
        test_retry_nested_rechecks_snapshot_in_lock,
        test_detect_format_cache_key_identity,
        test_prefix_offset_cache_key_identity,
        test_submit_idempotency_single_and_batch,
        test_submit_idempotency_invalid_and_failed_cleanup,
        test_submit_idempotency_concurrent_and_wait_timeout,
        test_xz_probe_memlimit_and_bounded_fallback,
    ]
    for fn in tests:
        fn()
        print("ok", fn.__name__)
    print("all priority backend tests passed")


if __name__ == "__main__":
    main()
