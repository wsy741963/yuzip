#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""原生 AES 端到端冒烟：不经 7-Zip，用 Rust 内核直接写/解 WinZip AES ZIP。

运行：YUZIP_AES_LIB=<libyuzip_aes.so|dylib> python3 -B tools/smoke_aes_native.py
"""
import os
import sys
import tempfile
import zipfile

sys.dont_write_bytecode = True
REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SRC_DIR = os.path.join(REPO_ROOT, "src")

PASSED = []


def check(name, cond, detail=""):
    if not cond:
        raise AssertionError("%s: %s" % (name, detail))
    PASSED.append(name)
    print("PASS", name)


def read_tree(root):
    files = {}
    for base, _dirs, names in os.walk(root):
        for name in names:
            path = os.path.join(base, name)
            with open(path, "rb") as fh:
                files[os.path.relpath(path, root).replace(os.sep, "/")] = fh.read()
    return files


def main():
    lib = os.environ.get("YUZIP_AES_LIB", "")
    if not lib or not os.path.isfile(lib):
        sys.stderr.write("需要先设置 YUZIP_AES_LIB 指向可用的原生库（libyuzip_aes.so/.dylib），当前：%s\n"
                         % (lib or "未设置"))
        return 1
    with tempfile.TemporaryDirectory(prefix="yuzip-smoke-aes-") as tmp:
        pkgvar = os.path.join(tmp, "pkgvar")
        os.makedirs(pkgvar)
        # 运行数据全部落在临时目录，避免写仓库内任何文件。
        os.environ["TRIM_APPDEST"] = os.path.join(tmp, "appdest")
        os.environ["TRIM_PKGVAR"] = pkgvar
        os.environ["YUZIP_VAULT"] = os.path.join(pkgvar, "passwords.json")
        os.environ["YUZIP_PARALLEL_FILE"] = os.path.join(pkgvar, "parallel.json")
        os.environ["YUZIP_TEMP_JOURNAL"] = os.path.join(pkgvar, "tempfiles.journal")
        os.environ["YUZIP_DEV_NO_ACL"] = "1"
        sys.path.insert(0, SRC_DIR)
        from yuzip_server import extract, jobs, zipwrite

        src = os.path.join(tmp, "src")
        os.makedirs(os.path.join(src, "folder", "sub"))
        os.makedirs(os.path.join(src, "folder", "empty"))
        os.makedirs(os.path.join(src, "other"))
        payload = {
            "folder/a.txt": b"alpha" * 100,
            "folder/sub/b.txt": b"beta-content",
            "other/c.txt": b"gamma",
        }
        for rel, data in payload.items():
            with open(os.path.join(src, rel), "wb") as fh:
                fh.write(data)

        archive = os.path.join(tmp, "aes.zip")
        password = "YuZip-AES-2027"
        zipwrite.zip_archive_aes(
            jobs.ephemeral_job("zip"),
            [os.path.join(src, "folder"), os.path.join(src, "other")],
            archive, password, "utf-8")

        with zipfile.ZipFile(archive) as zf:
            infos = [i for i in zf.infolist() if not i.is_dir()]
        check("归档成员全部为 WinZip AES（method 99 + 加密标志）",
              bool(infos) and all(i.compress_type == 99 and (i.flag_bits & 1) for i in infos),
              [(i.filename, i.compress_type, i.flag_bits) for i in infos])

        full = os.path.join(tmp, "out-full")
        count, skipped = extract.extract_zip_aes(
            jobs.ephemeral_job("extract"), archive, full, password, "utf-8")
        check("完整解压成员数正确", count == len(payload) and skipped == 0, (count, skipped))
        check("完整解压内容与目录结构一致",
              read_tree(full) == payload and os.path.isdir(os.path.join(full, "folder", "empty")),
              sorted(read_tree(full)))

        # 仅解出 folder/ 下成员，同级 other/ 不写出（目录选择修复的端到端验证）。
        sel = os.path.join(tmp, "out-folder")
        count, skipped = extract.extract_zip_aes(
            jobs.ephemeral_job("extract"), archive, sel, password, "utf-8", members=["folder"])
        want = {k: v for k, v in payload.items() if k.startswith("folder/")}
        check("按目录成员解压只写出 folder/ 下文件",
              count == len(want) and skipped == 0 and read_tree(sel) == want,
              (count, sorted(read_tree(sel))))
        check("同级 other/ 未被写出", not os.path.exists(os.path.join(sel, "other")),
              os.listdir(sel))

        empty = os.path.join(tmp, "out-none")
        try:
            extract.extract_zip_aes(
                jobs.ephemeral_job("extract"), archive, empty, password, "utf-8", members=["missing"])
        except RuntimeError as exc:
            check("非匹配成员报未匹配", "没有匹配到选中的文件" in str(exc), str(exc))
        else:
            check("非匹配成员报未匹配", False, "未抛出异常")
        check("非匹配成员不写出任何文件", read_tree(empty) == {}, sorted(read_tree(empty)))

    print("AES 原生冒烟通过（%d 项）" % len(PASSED))
    return 0


if __name__ == "__main__":
    sys.exit(main())
