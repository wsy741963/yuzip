#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""测试公共环境：7z 定位、运行数据隔离、临时根目录与测试 ACL 根。"""
import atexit
import os
import re
import shutil
import subprocess
import sys
import tempfile

_7Z_CHECK_CACHE = {}


def find_7z(default="/tmp/7zmac/7zz"):
    """优先 YUZIP_7Z，其次 PATH 常见 7-Zip 名，最后回退历史默认路径。"""
    return os.environ.get("YUZIP_7Z") or next(
        (p for p in (shutil.which(n) for n in ("7zz", "7zzs", "7z", "7za")) if p),
        default)


def _check_7z(path):
    """预跑 7z i 校验可执行文件确为 7-Zip，按 (realpath, mtime) 缓存结果。"""
    if not os.path.isfile(path):
        return False
    try:
        key = (os.path.realpath(path), os.stat(path).st_mtime_ns)
    except OSError:
        return False
    if key in _7Z_CHECK_CACHE:
        return _7Z_CHECK_CACHE[key]
    try:
        r = subprocess.run([path, "i"], capture_output=True, timeout=10)
        ok = r.returncode == 0 and b"7-Zip" in r.stdout
    except (OSError, subprocess.TimeoutExpired):
        ok = False
    _7Z_CHECK_CACHE[key] = ok
    return ok


def require_7z(server=None, default="/tmp/7zmac/7zz"):
    """定位 7z、预跑 7z i 验证可用并绑定到 server.SEVENZ；不可用时退出。"""
    path = find_7z(default)
    if not _check_7z(path):
        sys.exit("set YUZIP_7Z to a working 7-Zip executable (7z i check failed): %s" % path)
    if server is not None:
        server.SEVENZ = path
    return path


def make_root(prefix, env_names=()):
    """在环境变量父目录或 /tmp 下建唯一临时根，并注册只清理该确切子目录的退出清理。"""
    for name in env_names:
        value = os.environ.get(name)
        if value:
            base = os.path.realpath(value)
            os.makedirs(base, exist_ok=True)
            root = os.path.realpath(tempfile.mkdtemp(prefix="yuzip-test-root-", dir=base))
            atexit.register(shutil.rmtree, root, True)
            return root
    root = tempfile.mkdtemp(prefix=prefix, dir="/tmp")
    root = os.path.realpath(root)
    atexit.register(shutil.rmtree, root, True)
    return root


def isolate(var_dir, src_dir=None):
    """在 import server 前调用：把密码库/日志/并行设置隔离到 var_dir。"""
    os.environ["TRIM_PKGVAR"] = var_dir
    os.environ["YUZIP_TEMP_JOURNAL"] = os.path.join(var_dir, "tempfiles.journal")
    os.environ["YUZIP_VAULT"] = os.path.join(var_dir, "passwords.json")
    os.environ["YUZIP_PARALLEL_FILE"] = os.path.join(var_dir, "parallel.json")
    if src_dir and src_dir not in sys.path:
        sys.path.insert(0, src_dir)
    return var_dir


def test_var(prefix="yuzip-test-var-"):
    """独立的临时变量目录，退出时清理。"""
    var = tempfile.mkdtemp(prefix=prefix)
    atexit.register(shutil.rmtree, var, True)
    return var


def fresh_dir(path, root=None):
    """清空并重建测试目录；拒绝测试根外路径及 /tmp、$HOME、仓库根等危险目录。"""
    real = os.path.realpath(path)
    base = os.path.realpath(root) if root else real
    repo_root = os.path.realpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), os.pardir))
    tmp_real = os.path.realpath(tempfile.gettempdir())
    forbidden = {os.path.realpath(p) for p in (
        "/", os.path.expanduser("~"), tmp_real, "/tmp", "/private/tmp",
        repo_root, "/etc", "/usr", "/var", "/System")}
    try:
        inside = os.path.commonpath([real, base]) == base
    except ValueError:
        inside = False
    if not inside or real in forbidden or base in forbidden:
        raise ValueError("refuse to remove non-test path: %s" % path)
    if os.path.exists(real):
        shutil.rmtree(real)
    os.makedirs(real, exist_ok=True)
    return path


def allow_test_root(server, root):
    """放宽 server 的 VOL 根限制：只接受测试根目录自身，不放行其父目录。"""
    real = os.path.realpath(root)
    paths = {real}
    if real.startswith("/private/"):
        paths.add(real[8:])
    alt = "|".join(re.escape(p) for p in sorted(paths, key=len, reverse=True))
    server.VOL_RE = re.compile(r"^(?:" + alt + r")(/|$)")
    server.VOL_ROOT_RE = re.compile(r"^(?:" + alt + r")$")
    return real


def check_expected_counts(n_ok, n_fail, n_skip, env_name, include_skipped=False):
    """环境变量非空且为整数时核对执行/通过数与 SKIP_MAX；不满足打印差异并退出 1。"""
    problems = []
    raw_exp = os.environ.get(env_name, "")
    if raw_exp:
        try:
            expected = int(raw_exp)
        except ValueError:
            expected = None
        if expected is not None:
            actual = n_ok + n_skip if include_skipped else n_ok
            if actual != expected:
                problems.append("%s=%d，实际%s=%d (pass=%d, skip=%d, fail=%d)" % (
                    env_name, expected, " pass+skip" if include_skipped else " pass",
                    actual, n_ok, n_skip, n_fail))
    raw_skip = os.environ.get("SKIP_MAX", "")
    if raw_skip:
        try:
            skip_max = int(raw_skip)
        except ValueError:
            skip_max = None
        if skip_max is not None and n_skip > skip_max:
            problems.append("skip=%d 超过 SKIP_MAX=%d" % (n_skip, skip_max))
    if problems:
        print("用例计数自检失败:\n  " + "\n  ".join(problems), file=sys.stderr)
        sys.exit(1)
