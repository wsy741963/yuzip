# —— 职责：子进程执行：进度累计、run7z、管道泵 ——
import os
import queue as _queue
import subprocess
import threading
import time
from . import config as _yz_config

# 单次 7z 调用允许的最长无输出时间（停滞超时，非墙钟超时）。
RUN7Z_TIMEOUT = int(os.environ.get("YUZIP_RUN_TIMEOUT", "3600"))
# stdin 负载防御上限（8 MiB），避免超大 body 撑占内存。
MAX_STDIN_DATA = 8 * 1024 * 1024

class _ProgressLogAccumulator:
    """把 7-Zip -bsp1 的二进制输出解析成 job.progress 百分比 + 完整日志行（run7z 与 _pump_pipeline 共用）。"""
    def __init__(self, job=None, progress_base=0, progress_span=100):
        self.job = job
        self.base = progress_base
        self.span = progress_span
        self.tail = b""
        self.logbuf = ""

    @staticmethod
    def _final_line(raw):
        line = raw.rstrip("\r")
        if "\x08" in line:
            line = line.rsplit("\x08", 1)[-1]
        return line

    def feed(self, chunk):
        if isinstance(chunk, str):
            chunk = chunk.encode("utf-8", "surrogateescape")
        scan = self.tail + chunk
        # 7z -bsp1 用退格反复刷新百分比；只需取本块的最大值，不必对每个旧值加锁写回。
        best = -1
        for m in _yz_config.PROGRESS_RE.finditer(scan):
            val = int(m.group(1))
            if 0 <= val <= 100:
                mapped = self.base + int(val * self.span / 100)
                if mapped > best:
                    best = mapped
                # 7z -bsp1 的退格刷新单调不减；命中 100% 即封顶，提前退出省去后续扫描。
                if best >= self.base + self.span:
                    break
        if best >= 0:
            _yz_core._job_bump_progress(self.job, best)
            _yz_core._job_speed_progress(self.job, best)
        self.tail = scan[-_yz_config.LOG_TAIL:]  # 防 "4" 与 "5%" 被切到两个块
        self.logbuf += chunk.decode("utf-8", "surrogateescape")
        lines = []
        while "\n" in self.logbuf:
            raw, self.logbuf = self.logbuf.split("\n", 1)
            lines.append(self._final_line(raw))
        if len(self.logbuf) > _yz_config.LOG_BUFFER_MAX:
            self.logbuf = self.logbuf.rsplit("\x08", 1)[-1][-_yz_config.LOG_KEEP_TAIL:]
        return lines

    def flush(self):
        if self.logbuf:
            line = self._final_line(self.logbuf)
            self.logbuf = ""
            return [line]
        return []

def _kill_procs(procs):
    """杀掉并回收一串子进程，忽略已结束或已关闭的进程。"""
    for p in procs:
        if p is None:
            continue
        try:
            if p.poll() is None:
                p.kill()
        except Exception:
            pass
    for p in procs:
        if p is None:
            continue
        try:
            p.wait(timeout=5)
        except Exception:
            pass


def _spawn_reader(stream, queue, binary=True, close=False, stop_event=None):
    """后台线程把流喂进队列：binary 按块读，否则逐行读；结束时放入 None 哨兵。

    队列满时用短超时循环投递并检查 stop_event，防止消费方退出后 reader 永久卡死。
    """
    def _put(item):
        while True:
            if stop_event is not None and stop_event.is_set():
                return False
            try:
                queue.put(item, timeout=0.2)
                return True
            except _queue.Full:
                continue

    def _reader():
        try:
            if binary:
                while stop_event is None or not stop_event.is_set():
                    chunk = stream.read(_yz_config.LOG_CHUNK)
                    if not chunk:
                        break
                    if isinstance(chunk, str):
                        chunk = chunk.encode("utf-8", "surrogateescape")
                    if not _put(chunk):
                        break
            else:
                for line in stream:
                    if stop_event is not None and stop_event.is_set():
                        break
                    if not _put(line):
                        break
        except Exception as exc:
            if stop_event is None or not stop_event.is_set():
                _yz_http_helpers.log("reader thread failed: %s" % exc)  # 静默吞异常会掩盖中途读失败
        finally:
            if close:
                try:
                    stream.close()
                except Exception:
                    pass
            _put(None)

    t = threading.Thread(target=_reader, daemon=True)
    t.start()
    return t


def _watch_queue(job, queue, timeout, on_item, kill, fixed_deadline=None):
    """消费子进程输出直到哨兵；连续无输出超时或取消时调用 kill 并抛错。

    返回最后一块输出的单调时间，供调用方计算剩余等待时间。
    """
    last = time.monotonic()
    while True:
        remaining = ((fixed_deadline if fixed_deadline is not None else last + timeout) - time.monotonic())
        if remaining <= 0:
            try:
                kill()
            except Exception:
                pass
            raise subprocess.TimeoutExpired("pipeline", timeout)
        # 兜底取消进程表写入竞态，确保 0.5 秒内杀掉子进程。
        if _cancelled(job):
            kill()
            raise RuntimeError("任务已取消")
        try:
            item = queue.get(timeout=min(0.5, remaining))
        except _queue.Empty:
            continue
        if item is None:
            return last
        last = time.monotonic()
        on_item(item)


def run7z(args, job=None, timeout=None, capture_log=True, progress_base=0, progress_span=100, listing=None, stdin_data=None):
    # -y 必须紧跟命令，否则 -- 之后会被当成文件名。
    cmd = [_yz_config.SEVENZ, args[0], "-y"] + args[1:]
    _yz_http_helpers.log("7z job=%s action=%s" % ((job or {}).get("id", "preview"), args[0] if args else "-"))
    timeout = timeout if timeout is not None else RUN7Z_TIMEOUT
    slot_deadline = getattr(_yz_config.SLOT_TLS, "deadline", None)
    if not isinstance(slot_deadline, (int, float)) or isinstance(slot_deadline, bool):
        slot_deadline = None
    if stdin_data is not None and len(stdin_data) > MAX_STDIN_DATA:
        raise ValueError("stdin 数据超过大小上限")
    # 统一二进制块读取：capture_log=False 时不解析进度、整块累积；
    # capture_log=True 时用累加器解析 -bsp1 进度并还原日志行。
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE if stdin_data is not None else subprocess.DEVNULL,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, bufsize=0)
    # 先登记句柄、启动读取，再异步写 stdin，防止子进程先写满 stdout 时写端死锁。
    _yz_core._job_update(job, proc=proc, procs=[proc])
    queue = _queue.Queue(maxsize=64)
    writer_done = threading.Event()
    writer_done.set()
    stop_reader = threading.Event()
    reader_thread = None
    lines = []
    chunks = []
    live_log = bool(capture_log) and job is not None
    acc = _ProgressLogAccumulator(job, progress_base, progress_span) if live_log else None

    def _flush_line(line):
        lines.append(line)
        if line.strip():
            _yz_core._job_log(job, line)

    def _on_chunk(chunk):
        if acc is not None:
            # 进度解析 + 退格日志行 + 尾巴防截断 + logbuf 封顶统一在累加器里。
            for line in acc.feed(chunk):
                _flush_line(line)
        elif listing is not None:
            listing.feed(chunk)
        else:
            chunks.append(chunk)

    def _write_stdin():
        try:
            proc.stdin.write(stdin_data)
        except (BrokenPipeError, OSError, ValueError):
            pass
        finally:
            try:
                proc.stdin.close()
            except Exception:
                pass
            writer_done.set()

    try:
        reader_thread = _spawn_reader(proc.stdout, queue, binary=True, close=True, stop_event=stop_reader)
        if stdin_data is not None:
            if not stdin_data:
                proc.stdin.close()
            else:
                writer_done.clear()
                threading.Thread(target=_write_stdin, daemon=True).start()
                deadline = time.monotonic() + timeout
                if slot_deadline is not None:
                    deadline = min(deadline, slot_deadline)
                while not writer_done.wait(0.1):
                    if _cancelled(job):
                        raise RuntimeError("任务已取消")
                    if time.monotonic() >= deadline:
                        raise subprocess.TimeoutExpired("pipeline", timeout)
        last = _watch_queue(job, queue, timeout, _on_chunk, lambda: _kill_procs([proc]),
                            fixed_deadline=slot_deadline)
        if acc is not None:
            for line in acc.flush():
                _flush_line(line)
        wait_rem = last + timeout - time.monotonic()
        if slot_deadline is not None:
            wait_rem = min(wait_rem, slot_deadline - time.monotonic())
        proc.wait(timeout=max(0.001, wait_rem))
    except subprocess.TimeoutExpired:
        _kill_procs([proc])
        stop_reader.set()
        if slot_deadline is not None and time.monotonic() >= slot_deadline - 0.05:
            raise TimeoutError("同步请求执行超时，请稍后重试") from None
        raise RuntimeError("7-Zip 处理停滞超时（超过 %d 秒没有任何输出）" % timeout)
    except BaseException:
        _kill_procs([proc])
        stop_reader.set()
        raise
    finally:
        if proc.poll() is None:
            _kill_procs([proc])
        stop_reader.set()
        for stream in (proc.stdout, proc.stdin):
            if stream is not None:
                try:
                    stream.close()
                except Exception:
                    pass
        if reader_thread is not None:
            reader_thread.join(timeout=2)
        _yz_core._job_update(job, proc=None, procs=[])
    if _cancelled(job):
        raise RuntimeError("任务已取消")
    if acc is not None:
        return proc.returncode, "\n".join(lines)
    if listing is not None:
        return proc.returncode, listing.finish()
    # text=True 模式默认转换换行符，这里保持同样输出口径。
    text = b"".join(chunks).decode("utf-8", "surrogateescape")
    return proc.returncode, text.replace("\r\n", "\n").replace("\r", "\n")


def _pump_pipeline(job, procs, timeout=None, stream=None, log=None,
                   collect=False, deadline=None, parse_percent=False,
                   progress_base=0, progress_span=100, on_line=None):
    """多进程管道的带 deadline 等待（连续无输出才判卡死）；超时 kill 全部并抛 RuntimeError。"""
    timeout = timeout if timeout is not None else RUN7Z_TIMEOUT
    # deadline 显式传入或同步槽位时限存在时退化为绝对时限，不随输出续期。
    slot_deadline = getattr(_yz_config.SLOT_TLS, "deadline", None)
    fixed_deadline = min(deadline, slot_deadline) if deadline is not None and slot_deadline is not None else (
        deadline if deadline is not None else slot_deadline)
    lines = []

    def _remaining(last):
        if fixed_deadline is not None:
            return fixed_deadline - time.monotonic()
        return last + timeout - time.monotonic()

    def _append_line(line):
        if collect:
            lines.append(line)
        if on_line is not None:
            on_line(line)
        if log is not None and line.strip():
            _yz_core._job_log(job, line)

    # parse_percent 分支的进度/日志解析统一走累加器，与 run7z 同一份实现。
    acc = _ProgressLogAccumulator(job, progress_base, progress_span)

    def _on_item(item):
        if parse_percent:
            # 累加器已做退格取末段，直接收结果，不再经 _flush_line 二次处理。
            for line in acc.feed(item):
                _append_line(line)
        else:
            _append_line(item.rstrip("\r\n"))

    stop_reader = threading.Event()
    reader_thread = None
    try:
        if stream is not None:
            q = _queue.Queue(maxsize=64)
            # 二进制块读避免进度积压；text 管道逐行读，进度解析时 str 统一转 bytes。
            reader_thread = _spawn_reader(stream, q, binary=parse_percent, stop_event=stop_reader)
            last = _watch_queue(job, q, timeout, _on_item, lambda: _kill_procs(procs), fixed_deadline)
            if parse_percent:
                for line in acc.flush():
                    _append_line(line)
        else:
            last = time.monotonic()
        # 所有进程都必须在同一 deadline 内结束；逐行读取提前结束时也要等生产者。
        for p in procs:
            if p is None:
                continue
            remaining = _remaining(last)
            if remaining <= 0:
                raise subprocess.TimeoutExpired("pipeline", timeout)
            p.wait(timeout=remaining)
    except subprocess.TimeoutExpired:
        _kill_procs(procs)
        if slot_deadline is not None and time.monotonic() >= slot_deadline:
            raise TimeoutError("同步请求执行超时，请稍后重试") from None
        raise RuntimeError("管道处理停滞超时（超过 %d 秒没有任何输出）" % timeout) from None
    except BaseException:
        _kill_procs(procs)
        raise
    finally:
        if any(p is not None and p.poll() is None for p in procs):
            _kill_procs(procs)
        stop_reader.set()
        if reader_thread is not None:
            reader_thread.join(timeout=1.5)
        _yz_core._job_update(job, proc=None, procs=[])
    return "\n".join(lines)


def _cancelled(job):
    if job is None:
        return False
    event = job.get("_cancel_event")
    if event and event.is_set():
        job["cancelled"] = True
    return job.get("cancelled")
