"""解压基准：生成大 ZIP / tar.gz / 7z / 加密 ZIP / 海量小文件 ZIP，逐项记录耗时、CPU 与峰值 RSS（子进程 ru_maxrss）。

用法（无需 fnOS）：YUZIP_7Z=/path/to/7zz python3 tools/bench-extract.py [--size-mb 64]
"""
import argparse
import collections
import json
import os
import platform
import shutil
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
SRC = os.path.join(HERE, os.pardir, "src")
import testlib
ROOT = os.environ.get("YUZIP_BENCH_ROOT") or testlib.make_root("yuzip-bench-", ("YUZIP_TMP",))
if os.environ.get("YUZIP_BENCH_ROOT"):
    os.makedirs(ROOT, exist_ok=True)
_VAR_DIR = os.path.join(ROOT, "_var")
os.environ.setdefault("TRIM_PKGVAR", _VAR_DIR)
os.environ.setdefault("YUZIP_TEMP_JOURNAL", os.path.join(_VAR_DIR, "tempfiles.journal"))
os.environ.setdefault("YUZIP_VAULT", os.path.join(_VAR_DIR, "passwords.json"))
os.environ.setdefault("YUZIP_PARALLEL_FILE", os.path.join(_VAR_DIR, "parallel.json"))
# 本地基准不走 fnOS 网关 ACL。
os.environ.setdefault("YUZIP_DEV_NO_ACL", "1")
sys.path.insert(0, SRC)
import server as server  # noqa: E402


def _setup_vol(real):
    testlib.allow_test_root(server, real)
    testlib.require_7z(server)


def _job():
    return {"id": "bench", "cancelled": False, "log": collections.deque(maxlen=300),
            "progress": 0, "proc": None, "procs": [], "tempfiles": []}


def _make_samples(size_mb):
    src = os.path.join(ROOT, "src")
    os.makedirs(src, exist_ok=True)
    # 每个 MiB 块独立生成随机数据：重复同一块会人为拉高压缩率并虚增页缓存命中。
    big = os.path.join(src, "big.bin")
    with open(big, "wb") as f:
        for _ in range(size_mb):
            f.write(os.urandom(1 << 20))
    samples = {}

    def archive(name, fmt, sources, extra=None):
        out = os.path.join(ROOT, name)
        params = {"fmt": fmt, "sources": [sources], "output": out, "overwrite": True}
        if extra:
            params.update(extra)
        server.do_archive(_job(), params)
        return {"path": out, "params": {"overwrite": True}}

    samples["zip-big"] = archive("big.zip", "zip", big)
    samples["targz-big"] = archive("big.tar.gz", "tar.gz", big)
    samples["7z-big"] = archive("big.7z", "7z", big)

    aes_src = os.path.join(src, "aes.bin")
    with open(aes_src, "wb") as f:
        for _ in range(max(1, size_mb // 8)):
            f.write(os.urandom(1 << 20))
    aes_out = os.path.join(ROOT, "aes.zip")
    server.zip_archive_aes(_job(), [aes_src], aes_out, "bench-pw", encoding="utf-8")
    samples["zip-aes"] = {"path": aes_out,
                          "params": {"overwrite": True, "password": "bench-pw",
                                     "passwordEncoding": "utf-8"}}

    small = os.path.join(src, "small")
    os.makedirs(small, exist_ok=True)
    data = b"x" * 2048
    for i in range(2000):
        with open(os.path.join(small, "f%04d.txt" % i), "wb") as f:
            f.write(data)
    samples["zip-many"] = archive("many.zip", "zip", small)
    return samples


MIN_ABS_CPU = 0.05  # CPU 比较的最小绝对容差（秒），避免基线接近 0 时阈值过严
_METRICS = ("seconds", "cpu", "child_cpu")


def _bench_meta(size_mb):
    # 只记录跨机器稳定的字段：内核版本等每次 runner 升级都会变，用它做匹配会让基线永远失效。
    return {"machine": platform.machine(), "os": platform.system(), "size_mb": size_mb}


def _split_baseline(doc):
    """兼容新格式 {meta, samples} 与旧格式平铺 {sample: {...}}；返回 (meta, samples, 是否新格式)。"""
    if not isinstance(doc, dict):
        return {}, {}, False
    if isinstance(doc.get("samples"), dict):
        return doc.get("meta") or {}, doc["samples"], True
    if doc and all(isinstance(v, dict) and "seconds" in v for v in doc.values()):
        return {}, doc, False
    return {}, {}, False


def _baseline_payload(results, size_mb):
    return {"meta": _bench_meta(size_mb),
            "samples": {k: {m: v[m] for m in _METRICS} for k, v in results.items()}}


def evaluate_baseline(doc, results, size_mb, max_regress, max_cpu_regress, allow_rebuild=False):
    """返回 (回归消息列表, 需重建写回的基线文档或 None, 提示列表)。默认不匹配即失败，避免门禁被静默跳过。"""
    meta, base_samples, is_new = _split_baseline(doc)
    cur_meta = _bench_meta(size_mb)
    meta_match = (is_new and meta.get("size_mb") == size_mb
                  and meta.get("machine") == cur_meta["machine"]
                  and meta.get("os", cur_meta["os"]) == cur_meta["os"])
    missing = sorted(n for n in results if n not in base_samples)
    if not meta_match or missing:
        reason = []
        if not meta_match:
            reason.append("基线缺元数据或与当前系统/架构/尺寸不匹配（当前 %s/%s/%dMiB）"
                          % (cur_meta["os"], cur_meta["machine"], size_mb))
        if missing:
            reason.append("基线缺样本: %s" % ", ".join(missing))
        if allow_rebuild and results:
            return [], _baseline_payload(results, size_mb), reason + ["已按本次结果重建基线"]
        return reason + ["基线不匹配，性能回归门禁未执行；请在目标环境用 --save-baseline 重新采集"], None, reason

    regressions = []
    for name, cur in results.items():
        checks = [("seconds", max_regress, 0.0)]
        for key in ("cpu", "child_cpu"):
            if key in base_samples[name] and base_samples[name][key] > 0:
                checks.append((key, max_cpu_regress, MIN_ABS_CPU))
        for key, maxr, min_abs in checks:
            limit = max(base_samples[name][key] * (1 + maxr), min_abs)
            if cur[key] > limit:
                regressions.append("REGRESSION %-12s %s %.3f > %.3f (baseline %.3f, max-regress %s)"
                                   % (name, key, cur[key], limit, base_samples[name][key], maxr))
    return regressions, None, []


def main():
    import time
    import resource
    import statistics
    import math
    own, child = resource.RUSAGE_SELF, resource.RUSAGE_CHILDREN
    ap = argparse.ArgumentParser()
    ap.add_argument("--runs", type=int, default=1, help="每个样本独立运行次数，报告中位数和 P95")
    ap.add_argument("--size-mb", type=int, default=64, help="大文件样本大小（MiB）")
    ap.add_argument("--baseline", help="与基线 JSON 比较，任一用例耗时超过基线×(1+阈值) 则非零退出")
    ap.add_argument("--save-baseline", help="把本次耗时写入基线 JSON（如 baseline.json）")
    ap.add_argument("--rebuild-on-mismatch", action="store_true",
                    help="基线元数据不匹配时按本次结果重建并跳过比较（默认报错退出）")
    ap.add_argument("--max-regress", type=float, default=0.5,
                    help="允许的耗时回退比例（默认 0.5 即 1.5 倍）")
    ap.add_argument("--max-cpu-regress", type=float, default=5.0,
                    help="允许的 CPU 时间回退比例（默认 5.0；CPU 不受共享 runner 的 IO/调度抖动影响，比 wall-clock 稳定）")
    ap.add_argument("--one", nargs=3, metavar=("NAME", "ARCHIVE", "DEST"),
                    help=argparse.SUPPRESS)
    ap.add_argument("--params", default="{}", help=argparse.SUPPRESS)
    args = ap.parse_args()
    if args.runs < 1:
        ap.error("--runs 必须大于零")
    if args.one:
        params = json.loads(args.params)
        _setup_vol(os.path.realpath(ROOT))
        before = [resource.getrusage(who) for who in (own, child)]
        _t0 = time.perf_counter()
        server.do_extract(_job(), dict(params, path=args.one[1], dest=args.one[2]))
        duration = time.perf_counter() - _t0
        after = [resource.getrusage(who) for who in (own, child)]
        cpu = [round(sum(a[:2]) - sum(b[:2]), 3) for a, b in zip(after, before)]
        scale = 1024 if sys.platform == "darwin" else 1
        io = {k: sum(getattr(a, k) - getattr(b, k) for a, b in zip(after, before))
              for k in ("ru_inblock", "ru_oublock")}
        print(json.dumps({"seconds": round(duration, 3), "cpu": cpu[0],
                          "child_cpu": cpu[1], "rss_kb": after[0].ru_maxrss // scale,
                          "child_rss_kb": after[1].ru_maxrss // scale, **io}))
        return

    if not os.path.exists(ROOT):
        os.makedirs(ROOT, exist_ok=True)
    _setup_vol(os.path.realpath(ROOT))
    samples = _make_samples(args.size_mb)
    results = {}
    failed = []
    print("%-12s %9s %9s %10s %10s %10s %15s" % ("sample", "seconds", "py_cpu", "py_peak", "child_cpu", "child_peak", "in/out blocks"))
    for name in ("zip-big", "targz-big", "7z-big", "zip-aes", "zip-many"):
        path, params = samples[name]["path"], samples[name]["params"]
        dest = os.path.join(ROOT, "out-" + name)
        measurements = []
        for _ in range(args.runs):
            shutil.rmtree(dest, ignore_errors=True)
            env = dict(os.environ, YUZIP_BENCH_ROOT=ROOT)
            r = subprocess.run([sys.executable, os.path.abspath(__file__),
                                "--one", name, path, dest, "--params", json.dumps(params)],
                               capture_output=True, text=True, env=env)
            if r.returncode != 0:
                print("%-12s FAILED: %s" % (name, (r.stderr or r.stdout).strip().splitlines()[-1:]))
                failed.append(name)
                break
            measurements.append(json.loads(r.stdout.strip().splitlines()[-1]))
        if len(measurements) != args.runs:
            continue
        stats = {k: statistics.median(m[k] for m in measurements) for k in measurements[0]}
        stats["p95"] = sorted(m["seconds"] for m in measurements)[math.ceil(.95 * args.runs)-1]
        results[name] = stats
        print("%-12s %9.3f %9.3f %8.1f MB %10.3f %8.1f MB %8d/%d" % (name, stats["seconds"], stats["cpu"],
                                              stats["rss_kb"] / 1024, stats["child_cpu"], stats["child_rss_kb"] / 1024,
                                              stats["ru_inblock"], stats["ru_oublock"]))
        if args.runs > 1:
            print("  %d runs, P95 %.3fs" % (args.runs, stats["p95"]))
    status = 0
    if failed:
        print("failed samples: %s" % ", ".join(failed), file=sys.stderr)
        status = 1
    if args.save_baseline:
        with open(args.save_baseline, "w", encoding="utf-8") as fh:
            json.dump(_baseline_payload(results, args.size_mb), fh, indent=2, sort_keys=True)
    if args.baseline:
        with open(args.baseline, encoding="utf-8") as fh:
            base = json.load(fh)
        regressions, rebuild, notes = evaluate_baseline(
            base, results, args.size_mb, args.max_regress, args.max_cpu_regress,
            allow_rebuild=args.rebuild_on_mismatch)
        for note in notes:
            print("BASELINE NOTE: " + note, file=sys.stderr)
        if rebuild is not None and args.rebuild_on_mismatch:
            with open(args.baseline, "w", encoding="utf-8") as fh:
                json.dump(rebuild, fh, indent=2, sort_keys=True)
        for msg in regressions:
            print(msg, file=sys.stderr)
        if regressions:
            status = 1
    return status


if __name__ == "__main__":
    sys.exit(main() or 0)
