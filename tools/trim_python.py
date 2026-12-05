#!/usr/bin/env python3
"""把 python-build-standalone 的运行时裁剪成「纯标准库应用」所需的最小集合。

用法：python3 trim_python.py <源 runtime 目录> <目标目录>

源目录是 install_only_stripped 解压后的 python/install 布局（bin/、lib/）。
裁剪策略：
- 保留：python 主程序、libpython 动态库、完整标准库。
- 删除：site-packages / pip / idle / tkinter / tcl / tk / test / ensurepip /
  lib2to3 / pydoc_data / turtle 等与本项目无关的大块内容，以及所有 __pycache__。
- 把符号链接替换为实体文件（fnpack 不支持符号链接）。
- 最后统一清除 macOS 扩展属性（com.apple.provenance 等），
  避免 fnpack 打包、NAS 解压时出现噪音警告。

标准库本身只有约 20MB，完整保留最省心，避免白名单遗漏导致运行时报错；
真正的大头（python 二进制 + libpython，各约 30MB）无法裁剪。
"""
import os
import shutil
import subprocess
import sys


# 明确删除的目录名（出现在 lib/python3.12 下）。
DROP_DIRS = {
    "site-packages", "ensurepip", "idlelib", "tkinter", "turtledemo",
    "lib2to3", "pydoc_data", "test",
}
# 明确删除的单文件/通配前缀。
DROP_FILE_PREFIXES = (
    "turtle.py", "turtledemo", "_tkinter",
)


def clear_xattrs(path):
    """递归清除 macOS 扩展属性。优先用系统 xattr -cr 一次处理整棵目录；
    不可用时（非 macOS）跳过——Linux 上打包不会有这类扩展属性。"""
    if sys.platform != "darwin":
        return
    try:
        subprocess.run(["xattr", "-cr", path], check=False,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except OSError:
        pass


def copy_tree_without_symlinks(src, dst):
    """递归复制目录，遇到符号链接则解引用为实体文件/目录。"""
    os.makedirs(dst, exist_ok=True)
    for name in os.listdir(src):
        s = os.path.join(src, name)
        d = os.path.join(dst, name)
        if os.path.islink(s):
            # fnpack 不支持符号链接：解引用为真实内容。
            target = os.path.realpath(s)
            if os.path.isdir(target):
                copy_tree_without_symlinks(target, d)
            else:
                shutil.copy2(target, d)
        elif os.path.isdir(s):
            shutil.copytree(s, d, symlinks=False)
        else:
            shutil.copy2(s, d)


def trim(src, dst):
    if os.path.exists(dst):
        shutil.rmtree(dst)
    os.makedirs(dst)

    # 1) python 主程序（用真实文件名，不用软链）。
    bin_src = os.path.join(src, "bin")
    py = os.path.join(bin_src, "python3.12")
    if not os.path.isfile(py):
        raise SystemExit("python3.12 not found in %s" % bin_src)
    os.makedirs(os.path.join(dst, "bin"))
    shutil.copy2(py, os.path.join(dst, "bin", "python3.12"))

    # 2) libpython 动态库（真实文件名）。
    lib_src = os.path.join(src, "lib")
    libpy = os.path.join(lib_src, "libpython3.12.so.1.0")
    if not os.path.isfile(libpy):
        raise SystemExit("libpython3.12.so.1.0 not found in %s" % lib_src)
    os.makedirs(os.path.join(dst, "lib"))
    shutil.copy2(libpy, os.path.join(dst, "lib", "libpython3.12.so.1.0"))

    # 3) 完整标准库（解引用符号链接），再剔除无关内容。
    stdlib_src = os.path.join(lib_src, "python3.12")
    stdlib_dst = os.path.join(dst, "lib", "python3.12")
    copy_tree_without_symlinks(stdlib_src, stdlib_dst)
    for name in list(os.listdir(stdlib_dst)):
        p = os.path.join(stdlib_dst, name)
        if os.path.isdir(p) and name in DROP_DIRS:
            shutil.rmtree(p)
        elif os.path.isfile(p) and name.startswith(DROP_FILE_PREFIXES):
            os.unlink(p)
        elif name.startswith("config-") and os.path.isdir(p):
            shutil.rmtree(p)
    # lib-dynload 里的扩展模块也要按前缀过滤：图形界面模块对无界面的
    # 服务端毫无用处，之前只扫了标准库顶层，遗漏了这里的 .so 文件。
    dynload = os.path.join(stdlib_dst, "lib-dynload")
    if os.path.isdir(dynload):
        for name in os.listdir(dynload):
            if name.startswith(DROP_FILE_PREFIXES):
                os.unlink(os.path.join(dynload, name))
    # 清理所有字节码缓存（包括嵌套目录里的 __pycache__）。
    for root, dirs, files in os.walk(stdlib_dst, topdown=False):
        for d in dirs:
            if d == "__pycache__":
                shutil.rmtree(os.path.join(root, d))
        for f in files:
            if f.endswith(".pyc"):
                os.unlink(os.path.join(root, f))

    # 4) 统一清除 macOS 扩展属性，一次处理整棵目录。
    clear_xattrs(dst)

    total = sum(os.path.getsize(os.path.join(r, f))
                for r, _, fs in os.walk(dst) for f in fs)
    print("trimmed runtime: %s (%.1f MB)" % (dst, total / 1024 / 1024),
          file=sys.stderr)


if __name__ == "__main__":
    if len(sys.argv) != 3:
        raise SystemExit("usage: trim_python.py <src-runtime> <dst-runtime>")
    trim(sys.argv[1], sys.argv[2])
