import errno
import json
import os
import shutil
import stat
import tempfile
import threading
import uuid

# 同盘提交。只信任暂存中的文件，不将目标目录的外部变化当成任务产物。
def _discard_stage(stage):
    if not stage:
        return
    try:
        shutil.rmtree(stage)
    except FileNotFoundError:
        pass
    except OSError as exc:
        _yz_http_helpers.log("暂存清理未完成，保留日志：%s" % exc)
        return
    _yz_vault._temp_journal_remove_many((stage,))


def _raise_walk_error(error):
    raise error


def _check_budget(job, size):
    if job and job.get("_budget") and job["_expanded"] + size > job["_budget"]:
        raise _yz_extract.ExtractLimitExceeded("超过任务累计展开体积上限（%s）" % _yz_extract._human_bytes(job["_budget"]))


def _stamp(path):
    st = os.lstat(path)
    return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns


def _still_owned(path, files):
    try:
        return (path in files and not os.path.islink(path) and os.path.realpath(path) == path
                and files[path] == _stamp(path))
    except OSError:
        return False


def _stage_inventory(source, final, job):
    files, dirs, size = {}, [], 0

    def walk(folder, dest):
        nonlocal size
        if job.get("cancelled"):
            raise RuntimeError("任务已取消")
        dirs.append(dest)
        with os.scandir(folder) as it:
            entries = list(it)
        folder_size = 0
        subdirs = []
        for entry in entries:
            if entry.is_symlink():
                try:
                    isdir = entry.is_dir()
                except OSError:
                    isdir = False
                raise ValueError("拒绝提交符号链接目录" if isdir else "拒绝提交特殊文件")
            if entry.is_dir(follow_symlinks=False):
                subdirs.append((entry.path, os.path.join(dest, entry.name)))
            elif entry.is_file(follow_symlinks=False):
                st = entry.stat(follow_symlinks=False)
                files[os.path.join(dest, entry.name)] = (
                    st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)
                folder_size += st.st_size
            else:
                raise ValueError("拒绝提交特殊文件")
        size += folder_size
        _check_budget(job, size)
        for path, child_dest in subdirs:
            walk(path, child_dest)

    walk(source, final)
    return files, dirs, size


def _target_unchanged(dest, stamp, written_stamp=None):
    """目标仍是提交时的文件：前 4 项指纹一致，且（若给了）完整指纹一致。"""
    actual = _stamp(dest)
    return actual[:4] == stamp[:4] and (written_stamp is None or actual == written_stamp)


def _restore_entry(dest, old, stamp, written_stamp=None, unique=False):
    """把备份 old 放回 dest；提交回滚与 API 恢复共用同一套源/目标指纹校验。

    unique=True 时不覆盖用户后续写入（另选“恢复”名并用硬链接）；否则先删掉未被外部改动的新文件再换回原件。
    """
    _yz_pathutil.recheck_path(dest)
    if unique:
        if os.path.lexists(dest):
            dest = _yz_pathutil.unique_target(dest + ".恢复")
        os.link(old, dest, follow_symlinks=False)
        if _stamp(dest)[:4] != tuple(stamp)[:4] or _stamp(old) != _stamp(dest):
            try:
                os.unlink(dest)
            except OSError:
                pass
            raise ValueError("恢复期间文件发生变化，请手动核对")
        _sync_dir(os.path.dirname(dest))
        os.unlink(old)
        return dest
    if os.path.lexists(dest):
        if not _target_unchanged(dest, stamp, written_stamp):
            raise OSError("目标已被其他进程修改")
        os.unlink(dest)
    if old:
        _commit_move(old, dest)
    return dest


def _commit_safe_parent(parent):
    """每次落盘/移走前复核父目录 realpath、类型且非软链，防提交中途换链越界。"""
    _yz_pathutil.recheck_path(parent)
    st = os.lstat(parent)
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        raise ValueError("目标父目录在校验后发生变化，已取消: %s" % parent)


def _commit_move(src, dst):
    """同盘 rename 优先；EXDEV 跨盘回退复制刷盘后删源，失败清理副本且不动源文件。"""
    try:
        os.replace(src, dst)
    except OSError as exc:
        if exc.errno != errno.EXDEV:
            raise
        try:
            shutil.copy2(src, dst)
            with open(dst, "rb") as fh:
                os.fsync(fh.fileno())
            os.unlink(src)
        except BaseException:
            try:
                os.unlink(dst)
            except OSError:
                pass
            raise


def _commit_place(src, dest):
    """把暂存文件落到 dest，返回是否硬链接落位；跨盘/不支持硬链时排他创建复制并刷盘，不覆盖已有目标。"""
    try:
        os.link(src, dest)
    except FileExistsError:
        raise
    except OSError:
        fd = os.open(dest, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        st0 = os.fstat(fd)
        try:
            with os.fdopen(fd, "wb") as out_f, open(src, "rb") as in_f:
                shutil.copyfileobj(in_f, out_f, 1024 * 1024)
                out_f.flush()
                os.fsync(out_f.fileno())
            shutil.copystat(src, dest, follow_symlinks=False)
        except BaseException:
            try:
                cur = os.lstat(dest)
                if (cur.st_dev, cur.st_ino) == (st0.st_dev, st0.st_ino):
                    os.unlink(dest)
            except OSError:
                pass
            raise
        return False
    try:
        os.unlink(src)
    except OSError:
        try:
            os.unlink(dest)
        except OSError:
            pass
        raise
    return True


def _merge_stage_into(source, final, overwrite, job, files, dirs):
    # 备份独立于暂存区，回滚失败或异常断电时保留原件及路径映射。
    undo, created, written = {}, [], {}
    orig_stamps = {}
    backup = record = recovery = journal = None
    keep = False
    good_rec = good_j = 0
    backup_seq = 0
    try:
        for directory in dirs:
            _yz_pathutil.recheck_path(directory)
            if not os.path.lexists(directory):
                os.mkdir(directory)
                created.append(directory)
            elif not os.path.isdir(directory) or os.path.islink(directory):
                raise ValueError("目标位置被同名文件占用：" + directory)
        prefix = final if final.endswith(os.sep) else final + os.sep
        pending = list(files.items())
        pos = 0
        while pos < len(pending):
            chunk = pending[pos:pos + 128]
            pos += len(chunk)
            records = []
            rec_marks, j_marks = [], []
            for dest, stamp in chunk:
                if job.get("cancelled"):
                    raise RuntimeError("任务已取消")
                src = source + dest[len(final):] if dest.startswith(prefix) else os.path.join(
                    source, os.path.relpath(dest, final))
                parent = os.path.dirname(dest)
                _commit_safe_parent(parent)
                if os.path.islink(dest):
                    raise ValueError("目标路径在校验后发生变化，已取消: %s" % dest)
                old = None
                if os.path.lexists(dest):
                    if not overwrite:
                        continue
                    if not os.path.isfile(dest):
                        raise ValueError("目标位置被目录占用：" + dest)
                    if backup is None:
                        _commit_safe_parent(os.path.dirname(final) or ".")
                        backup = tempfile.mkdtemp(prefix=".yuzip-restore-", dir=os.path.dirname(final))
                        record = open(os.path.join(backup, "restore.jsonl"), "xb")
                        recovery = _open_recovery(backup, job.get("uid"))
                        journal = open(os.path.join(_registry(), recovery), "ab")
                    old = os.path.join(backup, str(backup_seq))
                    backup_seq += 1
                    orig_stamps[dest] = _stamp(dest)[:4]
                    record.write((json.dumps([os.path.basename(old), dest]) + "\n").encode("utf-8"))
                    journal.write((json.dumps([os.path.basename(old), dest, orig_stamps[dest]]) + "\n").encode("utf-8"))
                    rec_marks.append(record.tell())
                    j_marks.append(journal.tell())
                else:
                    rec_marks.append(None)
                    j_marks.append(None)
                records.append((dest, stamp, src, old))
            # 恢复记录先落盘，再移动原文件；同批文件共用一次 fsync，减少逐文件刷盘。
            if records and record and any(old for _, _, _, old in records):
                record.flush()
                os.fsync(record.fileno())
                journal.flush()
                os.fsync(journal.fileno())
            backed = []
            for (dest, stamp, src, old), mr, mj in zip(records, rec_marks, j_marks):
                if old:
                    _commit_safe_parent(os.path.dirname(dest))
                    _commit_move(dest, old)
                    undo[dest] = [old, stamp]
                    backed.append(dest)
                    good_rec, good_j = mr, mj
                    # EXDEV 复制回退会生成新 inode，补记真实备份指纹供恢复索引匹配。
                    moved = _stamp(old)[:4]
                    if orig_stamps.get(dest) != moved:
                        journal.write((json.dumps([os.path.basename(old), dest, moved]) + "\n").encode("utf-8"))
                        journal.flush()
                        os.fsync(journal.fileno())
                        good_j = journal.tell()
            if backed:
                _sync_dir(backup)
                for directory in {os.path.dirname(dest) for dest in backed}:
                    _sync_dir(directory)
            for dest, stamp, src, old in records:
                if job.get("cancelled"):
                    raise RuntimeError("任务已取消")
                _commit_safe_parent(os.path.dirname(dest))
                try:
                    linked = _commit_place(src, dest)
                except FileExistsError:
                    # 不覆盖时外部并发出现的同名文件直接跳过；非本任务创建，不进 undo/written。
                    if not overwrite:
                        continue
                    raise
                landed = _stamp(dest)
                written[dest] = landed
                if old:
                    undo[dest][1] = landed
                else:
                    undo[dest] = [None, landed]
                same = (landed[:4] == stamp[:4]) if linked else (landed[2] == stamp[2])
                if not same:
                    raise RuntimeError("目标文件在提交期间被其他程序修改")
            if records:
                for directory in {os.path.dirname(dest) for dest, _, _, _ in records}:
                    _sync_dir(directory)
        if job.get("cancelled"):
            raise RuntimeError("已停止提交，正在恢复")
        return written
    except BaseException as cause:
        # 回滚前剔除备份移动失败或未移动项的映射，避免恢复索引指向不存在的备份。
        if record is not None:
            try:
                record.truncate(good_rec)
                record.flush()
                os.fsync(record.fileno())
            except OSError:
                pass
        if journal is not None:
            try:
                journal.truncate(good_j)
                journal.flush()
                os.fsync(journal.fileno())
            except OSError:
                pass
        leftovers = []
        for dest, (old, stamp) in reversed(list(undo.items())):
            try:
                _restore_entry(dest, old, stamp, written.get(dest))
            except (OSError, ValueError):
                leftovers.append(dest)
        for directory in reversed(created):
            try:
                os.rmdir(directory)
            except OSError:
                pass
        if leftovers:
            keep = True
            raise RuntimeError("未完全恢复，保留外部变化。请检查 %s" % (backup or leftovers[0])) from cause
        raise
    finally:
        if journal:
            journal.close()
        if record:
            record.close()
        # 先清备份再销索引：清理失败保留恢复索引（keep=True）并记日志，避免无索引孤儿目录。
        if backup and not keep:
            try:
                shutil.rmtree(backup)
            except FileNotFoundError:
                pass
            except OSError as exc:
                keep = True
                _yz_http_helpers.log("覆盖备份目录清理失败，保留恢复索引供查询与重试清理：%s（%s）" % (backup, exc))
        if recovery:
            _end_recovery(recovery, keep)


def _commit_stage(layout, stage, job=None, overwrite=False, scan=None):
    job = job if job is not None else {}
    if not stage or not os.path.isdir(stage):
        return 0, 0
    final = layout["final"]
    try:
        job["_last_new_files"] = {}
        if not os.listdir(stage):
            if job.get("_expected_files"):
                job["_short_stage"] = True
            return 0, 0
        source = stage
        if layout["single"]:
            candidate = os.path.join(stage, layout["root"])
            if os.path.isdir(candidate) and not os.path.islink(candidate):
                source = candidate
        if scan is not None:
            _raw_files, raw_dirs, _raws, stamps = scan
            source_b = os.fsencode(source)
            prefix_b = source_b if source_b.endswith(b"/") else source_b + b"/"
            files, dirs, total = {}, [final], 0
            for bpath, stamp in stamps.items():
                if not bpath.startswith(prefix_b):
                    continue
                files[os.path.join(final, os.fsdecode(bpath[len(prefix_b):]))] = stamp
                total += stamp[2]
            for bpath in raw_dirs:
                if bpath.startswith(prefix_b):
                    dirs.append(os.path.join(final, os.fsdecode(bpath[len(prefix_b):])))
            dirs.sort(key=lambda path: (path.count(os.sep), path))
            _check_budget(job, total)
        else:
            files, dirs, _size = _stage_inventory(source, final, job)
        # 大小写不敏感卷、解码后同名等仍可能在暂存阶段合并，不可当作成功。
        expected = job.get("_expected_paths")
        if expected:
            prefix = layout["root"] + "/" if source != stage else ""
            for path in files:
                expected.discard(prefix + os.path.relpath(path, final))
        if expected or len(files) < job.get("_expected_files", 0):
            job["_short_stage"] = True
        _yz_pathutil.recheck_path(final)
        if job.get("cancelled"):
            raise RuntimeError("任务已取消")
        _yz_extract._set_stage(job, "正在提交文件")
        if not os.path.lexists(final):
            if source == stage:
                os.chmod(stage, 0o755)
            os.rename(source, final)
            if source == stage:
                _yz_vault._temp_journal_remove_many((stage,))
                stage = None
            written = files
        else:
            written = _merge_stage_into(source, final, overwrite, job, files, dirs)
        job["_last_new_files"] = written
        if getattr(job.get("_batch"), "pair", False):
            job["_volume_ids"] = {stamp[:4] for p, stamp in written.items() if _yz_batch._volume_key(p)}
        if job.get("_budget"):
            job["_expanded"] += sum(stamp[2] for stamp in written.values())
        return len(written), len(files) - len(written)
    finally:
        _discard_stage(stage)
        job.pop("_stage_dir", None)


# 可信索引仅存于应用数据目录。用户目录内的映射供人工查看，不用于决定恢复路径。
_recovery_lock = threading.Lock()
_active_backups = set()


def _registry():
    return os.path.join(os.path.dirname(_yz_vault.TEMP_JOURNAL), "recovery")


def _sync_dir(folder):
    fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _open_recovery(backup, uid):
    directory = _registry()
    os.makedirs(directory, mode=0o700, exist_ok=True)
    key = uuid.uuid4().hex
    path = os.path.join(directory, key)
    with _recovery_lock:
        with open(path, "x", encoding="utf8") as output:
            output.write(json.dumps([str(uid), backup, _stamp(backup)[:2]]) + "\n")
            output.flush()
            os.fsync(output.fileno())
        _sync_dir(directory)
        _sync_dir(os.path.dirname(backup))
        _active_backups.add(key)
    return key


def _end_recovery(key, keep):
    with _recovery_lock:
        if not keep:
            try:
                os.unlink(os.path.join(_registry(), key))
            except OSError:
                pass
        _active_backups.discard(key)


def _records(uid, key):
    if key in _active_backups or len(key) != 32 or not key.isalnum():
        return
    path = os.path.join(_registry(), key)
    # 同一恢复记录内重复的目录权限检查只向网关核实一次。
    denied_memo = {}

    def denied(target, mode):
        token = (target, mode)
        if token not in denied_memo:
            denied_memo[token] = _yz_acl.acl_denied(target, uid, mode)
        return denied_memo[token]

    with open(path, encoding="utf8") as src:
        owner, folder, identity = json.loads(next(src))
        if owner != str(uid) or tuple(identity) != _stamp(folder)[:2]:
            return
        _yz_pathutil.recheck_path(folder)
        if denied(folder, "read"):
            return
        for line in src:
            # 每条完整记录同步后才允许移走原件。断电产生的半行不影响此前已同步的记录。
            if not line.endswith("\n"):
                break
            index, dest, stamp = json.loads(line)
            old = os.path.join(folder, index)
            if not os.path.lexists(old):
                continue
            _yz_pathutil.recheck_path(old)
            _yz_pathutil.recheck_path(dest)
            if (not os.path.isfile(old) or os.path.islink(old) or _stamp(old)[:4] != tuple(stamp)
                    or denied(old, "read")
                    or denied(os.path.dirname(dest), "write")):
                continue
            yield old, dest, stamp


def recoveries(uid):
    rows = []
    with _recovery_lock:
        try:
            keys = os.listdir(_registry())
        except FileNotFoundError:
            return rows
        with _yz_acl.fresh_scope():
            for key in keys:
                try:
                    paths = []
                    count = 0
                    for old, dest, _ in _records(uid, key):
                        if count < 20:
                            paths.append(dest)
                        count += 1
                    if count:
                        rows.append({"id": key, "count": count, "folder": os.path.dirname(old),
                                     "paths": paths})
                except (OSError, ValueError, StopIteration, RuntimeError):
                    continue
    return rows


def restore(uid, key):
    """不覆盖用户的后续写入。以排他硬链接恢复，源和目标在同盘。"""
    restored = []
    with _recovery_lock:
        old = None
        denied_memo = {}
        with _yz_acl.fresh_scope():
            for old, dest, stamp in _records(uid, key):
                target = os.path.dirname(old)
                if target not in denied_memo:
                    denied_memo[target] = _yz_acl.acl_denied(target, uid, "write")
                if denied_memo[target]:
                    raise ValueError("没有恢复目录写权限")
                restored.append(_restore_entry(dest, old, stamp, unique=True))
        if not restored:
            raise ValueError("没有可恢复的文件，请刷新并检查权限")
        # 未恢复、被修改的备份保留。只清理已空的恢复目录。
        folder = os.path.dirname(old)
        if os.listdir(folder) == ["restore.jsonl"]:
            os.unlink(os.path.join(folder, "restore.jsonl"))
            os.rmdir(folder)
            os.unlink(os.path.join(_registry(), key))
    return restored
