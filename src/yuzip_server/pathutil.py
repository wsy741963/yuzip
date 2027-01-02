# —— 职责：路径校验与浏览：safe_path、recheck_path、stat_sources、browse_dirs、safe_join ——
import os
import threading
from concurrent.futures import ThreadPoolExecutor
from . import config as _yz_config

_IO_POOL = None
_IO_POOL_LOCK = threading.Lock()

def _io_pool():
    """共享文件/ACL 查询线程池：避免每个请求新建/销毁线程池的固定开销。"""
    global _IO_POOL
    with _IO_POOL_LOCK:
        if _IO_POOL is None:
            _IO_POOL = ThreadPoolExecutor(
                max_workers=max(4, min(_yz_acl.ACL_POOL_SIZE, 32)),
                thread_name_prefix="yuzip-io")
        return _IO_POOL

def safe_path(path, must_exist=False):
    """校验用户（前端）提供的 /volN/... 路径。"""
    if not isinstance(path, str) or not path.strip():
        raise ValueError("路径不能为空")
    if not path.startswith("/"):
        raise ValueError("路径必须是 /volN/... 开头的绝对路径")
    norm = os.path.normpath(path)
    if not _yz_config.VOL_RE.match(norm) or _yz_config.VOL_ROOT_RE.match(norm):
        raise ValueError("只允许访问 /volN/ 存储路径（不能直接使用卷根目录）")
    real = os.path.realpath(norm)
    if not _yz_config.VOL_RE.match(real) or _yz_config.VOL_ROOT_RE.match(real):
        raise ValueError("路径指向存储区域之外")
    if must_exist and not os.path.exists(real):
        raise ValueError("路径不存在: %s" % path)
    # 返回解析后的 realpath，让校验与后续读写针对同一个名称。
    return real

def default_dest_dir(path, uid):
    """默认解压目标：非卷根取所在目录；卷根优先落到对应用户目录，否则提示手动选择。"""
    parent = os.path.dirname(os.path.normpath(path))
    if not _yz_config.VOL_ROOT_RE.match(parent):
        return parent
    if _yz_core.valid_uid(uid):
        user_dir = os.path.join(parent, str(int(uid)))
        if os.path.isdir(user_dir):
            return user_dir
    raise ValueError("无法确定默认解压目录，请手动选择解压目标目录")


def recheck_path(path):
    """写入前复核：重新求 realpath，与传入值不一致即拦下 TOCTOU 越界写。"""
    if os.path.realpath(path) != path:
        raise ValueError("目标路径在校验后发生变化，已取消: %s" % path)

def stat_sources(paths, uid):
    """返回每个源文件的大小/类型信息，以便界面显示文件列表。"""
    if not isinstance(paths, list):
        raise ValueError("paths 必须是数组")
    if len(paths) > _yz_core.STAT_MAX_PATHS:
        raise ValueError("一次最多统计 %d 个路径" % _yz_core.STAT_MAX_PATHS)
    def _stat_one(raw):
        item = {"path": raw, "size": 0, "files": 0, "dir": False, "error": ""}
        try:
            p = safe_path(raw, must_exist=True)
            item["path"] = p
            if _yz_acl.acl_denied(p, uid, "read"):
                raise ValueError("没有读取权限")
            if os.path.isdir(p):
                item["dir"] = True
                # scandir 复用 DirEntry 缓存的 stat，避免 os.walk + getsize 对每个文件再发一次 stat 系统调用。
                limit = _yz_core.STAT_MAX_FILES
                dir_limit = 50000
                depth_limit = 64
                stack = [(p, 0)]
                dirs_seen = 0
                truncated = dir_truncated = False
                partial_acl_error = False
                while stack and not truncated:
                    current, depth = stack.pop()
                    subdirs = []
                    try:
                        with os.scandir(current) as entries:
                            for entry in entries:
                                if item["files"] >= limit:
                                    truncated = True
                                    break
                                try:
                                    if entry.is_dir(follow_symlinks=False):
                                        if depth + 1 > depth_limit:
                                            dir_truncated = True
                                            continue
                                        if dirs_seen >= dir_limit:
                                            dir_truncated = True
                                            truncated = True
                                            break
                                        dirs_seen += 1
                                        subdirs.append(entry.path)
                                        continue
                                    # 与 os.walk 默认行为一致：指向目录的符号链接不计入文件统计
                                    if entry.is_symlink() and entry.is_dir(follow_symlinks=True):
                                        continue
                                    try:
                                        item["size"] += entry.stat(follow_symlinks=False).st_size
                                        item["files"] += 1
                                    except OSError:
                                        pass
                                except OSError:
                                    pass
                    except OSError:
                        continue
                    if truncated or not subdirs:
                        continue
                    # 子目录批量预热 ACL 缓存（内部每 100 条一次批量 RPC），避免逐子目录串行 RPC。
                    for start in range(0, len(subdirs), 500):
                        try:
                            _yz_acl.check_acl_batch(subdirs[start:start + 500], uid, "read")
                        except Exception:
                            pass
                    for sub in subdirs:
                        try:
                            denied, transient = _yz_acl.acl_denied_status(sub, uid)
                        except Exception:
                            denied, transient = True, True
                        if denied:
                            # 明确无权限的子目录跳过属正常行为；网关异常导致的跳过需标注结果不完整。
                            if transient:
                                partial_acl_error = True
                            continue
                        stack.append((sub, depth + 1))
                errors = []
                if truncated:
                    errors.append("目录文件过多，仅统计前 %d 个" % limit)
                if dir_truncated:
                    errors.append("目录数量或层级过多，统计结果可能不完整")
                if partial_acl_error:
                    errors.append("部分子目录权限查询异常，统计结果可能不完整")
                if errors:
                    item["error"] = "；".join(errors)
            else:
                item["size"] = os.path.getsize(p)
                item["files"] = 1
        except Exception as exc:
            item["error"] = str(exc)
        return item

    # ACL 查询是网络往返：多个源路径先批量预热缓存再并行统计，避免逐个串行拖慢批量统计。
    if len(paths) > 1:
        try:
            _yz_acl.check_acl_batch([raw for raw in paths if isinstance(raw, str)], uid, "read")
        except Exception:
            pass
        out = list(_io_pool().map(_stat_one, paths))
    else:
        out = [_stat_one(raw) for raw in paths]
    return out

def authorized_roots(uid):
    """列出当前用户可访问的存储根（卷根与用户主目录），供浏览器快捷跳转。"""
    roots = []
    seen = set()
    uid_text = str(uid)

    def add(path, label):
        if path in seen or not os.path.isdir(path):
            return
        try:
            if _yz_acl.acl_denied(path, uid, "read"):
                return
        except Exception as exc:
            _yz_http_helpers.log("校验路径权限失败，跳过该根目录: %s" % exc)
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

def browse_dirs(path, uid, *, offset=0, limit=0, query="", dirs_only=False):
    """列出 /volN/... 下的文件或文件夹供路径选择器使用；允许卷根与用户主目录根本身。"""
    if not path:
        for vol in range(1, 10):
            guess = "/vol%d/%d" % (vol, int(uid)) if _yz_core.valid_uid(uid) else "/vol%d/1000" % vol
            if os.path.isdir(guess):
                path = guess
                break
        if not path:
            raise ValueError("找不到可浏览的目录")
    path = os.path.normpath(path.strip())
    if not _yz_config.VOL_RE.match(path) and not _yz_config.VOL_ROOT_RE.match(path):
        raise ValueError("只能浏览 /volN/ 下的目录")
    real = os.path.realpath(path)
    if not _yz_config.VOL_RE.match(real) and not _yz_config.VOL_ROOT_RE.match(real):
        raise ValueError("路径指向存储区域之外")
    if _yz_acl.acl_denied(real, uid, "read"):
        raise ValueError("无权浏览此目录，请先在设置中添加授权")
    if not os.path.isdir(real):
        raise ValueError("不是目录: %s" % path)
    # 先校验分页参数，避免非法请求白白扫描并排序整个目录。
    if type(offset) is not int or offset < 0 or type(limit) is not int or not 0 <= limit <= 200 or (offset and not limit):
        raise ValueError("无效的目录分页参数")
    # 一次 scandir 只暂存名字与类型，路径字符串仅对当前页拼接，减少大目录内存与分配。
    try:
        with os.scandir(real) as it:
            scanned = []
            for entry in it:
                if entry.name.startswith(".") or (query and query.casefold() not in entry.name.casefold()):
                    continue
                try:
                    is_dir = entry.is_dir()
                    if not (is_dir or (not dirs_only and entry.is_file())):
                        continue
                except OSError:
                    continue
                scanned.append((entry.name, is_dir))
    except OSError as exc:
        raise ValueError("无法读取目录: %s" % exc)
    scanned.sort(key=lambda t: t[0])

    def _visible(item):
        name, is_dir = item
        child = os.path.join(real, name)
        if _yz_acl.acl_denied(child, uid, "read"):
            return None
        return {"name": name, "path": child, "dir": is_dir}

    # ACL 查询是网络往返，大目录首次浏览串行会拖到数秒；小并发池摊平延迟。
    todo = scanned[offset:offset+limit] if limit else scanned
    entries = []
    # 每 200 项一批预热 ACL 读缓存（内部每 100 条一次批量 RPC），仍走 acl_denied 保留授权根边界检查。
    for start in range(0, len(todo), 200):
        part = todo[start:start + 200]
        try:
            _yz_acl.check_acl_batch([os.path.join(real, _name) for _name, _is_dir in part], uid, "read")
        except Exception:
            pass
        if len(part) > 1:
            entries.extend(e for e in _io_pool().map(_visible, part) if e)
        else:
            entries.extend(e for e in (_visible(t) for t in part) if e)
    result = {"path": real, "entries": entries, "ok": True}
    if limit and offset + limit < len(scanned):
        result["next"] = offset + limit
    return result

def safe_join(base, member, base_real=None):
    """把成员名拼接到 base 下，拒绝目录穿越/绝对路径；base_real 可由调用方预传入。"""
    member = member.replace("\\", "/")
    if member.startswith("/") or (len(member) >= 2 and member[0].isalpha() and member[1] == ":"):
        raise ValueError("压缩包包含绝对路径: %s" % member)
    parts = []
    for part in member.split("/"):
        if part in ("", ".", ".."):
            if part == "..":
                raise ValueError("压缩包包含非法路径: %s" % member)
            continue
        parts.append(part)
    target = os.path.normpath(os.path.join(base, *parts))
    if base_real is None:
        base_real = os.path.realpath(base)
    target_real = os.path.realpath(target)
    if target_real != base_real and not target_real.startswith(base_real + os.sep):
        raise ValueError("压缩包包含越界路径: %s" % member)
    return target_real


def unique_target(path, reserved=None):
    """被占用时按 7-Zip 规则造不冲突的新名字；序号插在最后一个扩展名前（a.tar.gz → a.tar_1.gz），无扩展名或点开头时接末尾。"""
    if (reserved is None or path not in reserved) and not os.path.exists(path):
        return path
    folder, name = os.path.split(path)
    stem, ext = os.path.splitext(name)
    number = 1
    while True:
        candidate = os.path.join(folder, "%s_%d%s" % (stem, number, ext))
        if (reserved is None or candidate not in reserved) and not os.path.exists(candidate):
            return candidate
        number += 1
