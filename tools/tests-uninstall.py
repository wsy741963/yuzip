"""卸载脚本回归测试（无需 fnOS，直接在本机 bash 沙箱跑 template/cmd 下脚本）。

    python3 tests-uninstall.py

覆盖：
- 官方布局 TRIM_APPDEST=<root>/target，生命周期脚本位于 <root>/cmd/
- 卸载前脚本把 keep/delete 选择写到所有候选目录（单点丢失修复）
- 回调在向导变量缺失时能从残留标记读到 delete
- delete 清理 TRIM_PKGTMP 与 TRIM_PKGVAR 下各账号设置、密码库及其密钥
- is_app_dir 对目录名/父目录忽略大小写，且不会误删 target 或非应用目录
- keep 保留密码库；运行态 socket/PID（含自定义 SOCKET_PATH）一律清理
- uninstall_init 优先调用同目录 cmd/main stop，并回退 APPDEST/../cmd/main
- main stop 失败时按 app.pid + cmdline 兜底停服；拒绝误杀非本应用进程并写日志
"""
import os
import shutil
import subprocess
import sys
import tempfile
from contextlib import contextmanager

HERE = os.path.dirname(os.path.abspath(__file__))
INIT = os.path.join(HERE, os.pardir, "template", "cmd", "uninstall_init")
CALLBACK = os.path.join(HERE, os.pardir, "template", "cmd", "uninstall_callback")
ok, fail = [], []


def check(name, fn):
    try:
        result = fn()
        if result is False:
            raise AssertionError("check returned False")
        ok.append(name)
        print("PASS", name, "" if result is None else str(result)[:120])
    except Exception as e:
        fail.append((name, repr(e)))
        print("FAIL", name, "->", repr(e)[:300])


def run(script, expect_rc=0, **env):
    # 最小环境白名单：仅注入 PATH 与用例变量，避免宿主 TRIM_*/代理变量干扰。
    e = {"PATH": os.environ.get("PATH", "/usr/bin:/bin")}
    e.update({k: str(v) for k, v in env.items()})
    p = subprocess.run(["bash", script], env=e, capture_output=True, text=True, timeout=30)
    if expect_rc is not None:
        assert p.returncode == expect_rc, "脚本退出码 %s（期望 %s）: %s %s" % (
            p.returncode, expect_rc, p.stdout, p.stderr)
    return p


@contextmanager
def tmpdir():
    """建临时目录，退出时清理；替代每个测试重复的 mkdtemp + try/finally。"""
    root = tempfile.mkdtemp(prefix="yuzip-uninst-")
    try:
        yield root
    finally:
        shutil.rmtree(root, ignore_errors=True)


def d(path):
    os.makedirs(path, exist_ok=True)
    return path


def touch(path, content="x"):
    with open(path, "w") as f:
        f.write(content)
    return path


def make_layout(root, main_body=None):
    """官方包布局：<root>/target 为 TRIM_APPDEST，生命周期脚本在 <root>/cmd/。"""
    cmd_dir = d(os.path.join(root, "cmd"))
    target = d(os.path.join(root, "target"))
    init = os.path.join(cmd_dir, "uninstall_init")
    cb = os.path.join(cmd_dir, "uninstall_callback")
    shutil.copy(INIT, init)
    shutil.copy(CALLBACK, cb)
    os.chmod(init, 0o755)
    os.chmod(cb, 0o755)
    if main_body is not None:
        main = touch(os.path.join(cmd_dir, "main"), main_body)
        os.chmod(main, 0o755)
    return init, cb, target, cmd_dir


RECORDING_MAIN_OK = """#!/bin/bash
p="$(cd "$(dirname "$0")" && pwd -P)/$(basename "$0")"
printf '%s %s\\n' "$p" "${1:-}" >> "$STUB_LOG"
exit 0
"""

RECORDING_MAIN_FAIL = """#!/bin/bash
p="$(cd "$(dirname "$0")" && pwd -P)/$(basename "$0")"
printf '%s %s\\n' "$p" "${1:-}" >> "$STUB_LOG"
printf 'simulated main stop failure\\n' >&2
exit 1
"""


def stop_child(proc):
    if proc is None:
        return
    if proc.poll() is None:
        try:
            proc.terminate()
            proc.wait(timeout=5)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass
    try:
        proc.wait(timeout=5)
    except Exception:
        pass


def test_delete_choice_survives_etc_wipe():
    with tmpdir() as root:
        init_p, cb_p, appdest, _ = make_layout(root)
        etc = d(root + "/@appconf/com.yu.yuzip")
        var = d(root + "/@appdata/com.yu.yuzip")
        tmp = d(root + "/@apptemp/com.yu.yuzip")
        touch(var + "/passwords.json")
        touch(tmp + "/stale.tmp")
        touch(appdest + "/keep-target-sentinel")
        env = dict(TRIM_APPDEST=appdest, TRIM_PKGETC=etc, TRIM_PKGVAR=var, TRIM_PKGTMP=tmp)
        run(init_p, wizard_uninstall_action="delete", **env)
        mark = ".YuZip-uninstall-action"
        assert all(os.path.exists(os.path.join(p, mark)) for p in (etc, var, tmp)), \
            "选择标记必须写到所有候选目录"
        # 模拟回调前清空 etc 标记且未注入向导变量。
        os.unlink(etc + "/" + mark)
        run(cb_p, **env)
        assert not os.path.exists(var + "/passwords.json"), "delete 必须清密码库"
        assert not os.path.exists(tmp + "/stale.tmp"), "delete 必须清 PKGTMP"
        assert not os.path.exists(etc + "/" + mark), "标记本身必须清掉"
        assert os.path.exists(appdest + "/keep-target-sentinel"), "不得误删 target 目录内容"
        return "官方布局多点标记 + PKGTMP 清理 + 不碰 target"


check("delete choice survives etc wipe", test_delete_choice_survives_etc_wipe)


def test_keep_preserves_data_but_cleans_runtime():
    with tmpdir() as root:
        init_p, cb_p, dest, _ = make_layout(root)
        var = d(root + "/@appdata/com.yu.yuzip")
        touch(var + "/passwords.json")
        touch(var + "/info.log")
        touch(var + "/app.pid")
        touch(var + "/app.sock")
        custom_socket = touch(root + "/custom.sock")
        run(init_p, wizard_uninstall_action="keep", TRIM_APPDEST=dest, TRIM_PKGVAR=var)
        run(cb_p, wizard_uninstall_action="keep", TRIM_PKGVAR=var,
            TRIM_APPDEST=dest, SOCKET_PATH=custom_socket)
        assert os.path.exists(var + "/passwords.json"), "keep 必须保留密码库"
        assert os.path.exists(var + "/info.log"), "keep 必须保留日志"
        assert not os.path.exists(var + "/app.pid"), "PID 文件必须清理"
        assert not os.path.exists(var + "/app.sock"), "socket 必须清理"
        assert not os.path.exists(custom_socket), "自定义 SOCKET_PATH 必须清理"
        return "keep 保留数据、清理运行态"


check("keep preserves data but cleans runtime", test_keep_preserves_data_but_cleans_runtime)


def test_feature_data_lifecycle():
    with tmpdir() as root:
        init_p, cb_p, appdest, _ = make_layout(root)
        var = d(root + "/@appdata/com.yu.yuzip")
        etc = d(root + "/@appconf/com.yu.yuzip")
        paths = {
            "settings.json": '{"recursiveDepth":2}',
            "settings-1000.json": '{"autoPassword":true,"autoStartFromOpen":true}',
            "settings-1001.json": '{"recursiveExtract":true,"detectHiddenArchives":true,"keepHiddenCarriers":true,"recursiveLimit":333,"cleanupNested":true,"deleteOriginal":true}',
            "passwords.json": "encrypted-vault",
            "passwords.json.key": "vault-key",
            "downloads-1000.json": "monitor rules",
            "download-login-1000/session": "CLI state",
            "parallel.json": "5",
            "recovery/registry-id": "file stamps",
        }
        d(var + "/download-login-1000")
        d(var + "/recovery")
        for name, data in paths.items():
            touch(os.path.join(var, name), data)
        other = touch(root + "/settings-1000.json")
        env = dict(TRIM_APPDEST=appdest, TRIM_PKGVAR=var, TRIM_PKGETC=etc)
        for action in ("keep", "delete"):
            run(init_p, wizard_uninstall_action=action, **env)
            run(cb_p, **env)  # 回调仅从本次卸载标记恢复选择
            for name, data in paths.items():
                path = os.path.join(var, name)
                if action == "keep":
                    with open(path) as fh:
                        assert fh.read() == data, name
                else:
                    assert not os.path.exists(path), name
            assert os.path.exists(other), "不可清理应用目录外的同名文件"
            assert not os.path.exists(var + "/.YuZip-uninstall-action")


check("keep/delete legacy and per-user settings, encrypted vault and key", test_feature_data_lifecycle)


def test_app_dir_case_insensitive_and_safe():
    with tmpdir() as root:
        _, cb_p, appdest, _ = make_layout(root)
        mixed = d(root + "/@APPDATA/COM.YU.YUZIP")
        foreign = d(root + "/mydata/com.yu.yuzip")
        touch(mixed + "/passwords.json")
        touch(foreign + "/passwords.json")
        run(cb_p, wizard_uninstall_action="delete", TRIM_APPDEST=appdest,
            TRIM_PKGVAR=mixed, TRIM_PKGETC=foreign)
        assert not os.path.exists(mixed + "/passwords.json"), \
            "目录名/父目录大小写不同也应识别为应用目录"
        assert os.path.exists(foreign + "/passwords.json"), \
            "父目录不是应用系统目录时绝不能删用户文件"
        return "is_app_dir 忽略大小写且不误删用户目录"


check("app dir case-insensitive and safe", test_app_dir_case_insensitive_and_safe)


def test_official_appdest_target_and_pkgvar_cleaned():
    with tmpdir() as root:
        _, cb_p, appdest, _ = make_layout(root)
        var = d(root + "/@appdata/com.yu.yuzip")
        for name in ("passwords.json", "parallel.json", "settings-1000.json"):
            touch(os.path.join(var, name))
        touch(appdest + "/server.py")
        run(cb_p, wizard_uninstall_action="delete", TRIM_APPDEST=appdest, TRIM_PKGVAR=var)
        for name in ("passwords.json", "parallel.json", "settings-1000.json"):
            assert not os.path.exists(os.path.join(var, name)), name + " 必须清理"
        assert os.path.exists(appdest + "/server.py"), \
            "TRIM_APPDEST 是 target 安装目录，回调不得把它当 @appdata 清空"
        return "TRIM_APPDEST=<root>/target，数据由 TRIM_PKGVAR 正确清理"


check("official appdest target layout cleans pkgvar", test_official_appdest_target_and_pkgvar_cleaned)


def test_init_writes_remaining_dirs_when_first_unwritable():
    with tmpdir() as root:
        init_p, _, appdest, _ = make_layout(root)
        etc_file = touch(root + "/etc_blocked") # 非目录，mkdir -p 会失败。
        var = d(root + "/@appdata/com.yu.yuzip")
        tmp = d(root + "/@apptemp/com.yu.yuzip")
        run(init_p, wizard_uninstall_action="delete", TRIM_APPDEST=appdest,
            TRIM_PKGETC=etc_file, TRIM_PKGVAR=var, TRIM_PKGTMP=tmp)
        mark = ".YuZip-uninstall-action"
        assert os.path.exists(var + "/" + mark) and os.path.exists(tmp + "/" + mark), \
            "第一处不可写时仍应在其余目录落标记"
        return "首目录不可写时其余目录仍落标记"


check("init writes remaining dirs when first unwritable",
      test_init_writes_remaining_dirs_when_first_unwritable)


def test_missing_env_defaults_no_root_cleanup():
    """最小环境真实执行回调：set -u 下不崩，且变量缺失也不会清空当前目录。"""
    with tmpdir() as root:
        cbdir = os.path.join(root, "cmd")
        d(cbdir)
        cb = os.path.join(cbdir, "uninstall_callback")
        shutil.copy(CALLBACK, cb)
        sentinel = os.path.join(root, "keep.txt")
        with open(sentinel, "w", encoding="utf-8") as fh:
            fh.write("keep")
        # 显式把 TRIM_* 目录指到本用例私有 tmpdir，避免默认 PKGVAR=/tmp/YuZip-var 删真实运行态文件。
        appdest = d(os.path.join(root, "target"))
        pkgvar = d(os.path.join(root, "pkgvar"))
        pktmp = d(os.path.join(root, "pkgtmp"))
        pkgetc = d(os.path.join(root, "pkgetc"))
        for p in (os.path.join(pkgvar, "app.sock"), os.path.join(pkgvar, "app.pid"),
                  os.path.join(appdest, "app.sock")):
            touch(p)
        # 不传 wizard_uninstall_action → 默认 keep、SELF_DIR=root；回调在 set -u 下应正常执行。
        run(cb, TRIM_APPDEST=appdest, TRIM_PKGVAR=pkgvar,
            TRIM_PKGTMP=pktmp, TRIM_PKGETC=pkgetc)
        assert os.path.exists(sentinel), "缺失环境变量导致误删了非应用目录内容"
        assert not os.path.exists(os.path.join(pkgvar, "app.sock")), "私有 PKGVAR 的 app.sock 应清理"
        assert not os.path.exists(os.path.join(pkgvar, "app.pid")), "私有 PKGVAR 的 app.pid 应清理"
    return "缺失环境变量: set -u 下不崩且不误删"


check("missing env defaults", test_missing_env_defaults_no_root_cleanup)


def test_uninstall_init_calls_main_stop_and_fallback():
    with tmpdir() as root:
        init_p, _, appdest, cmd_dir = make_layout(root, RECORDING_MAIN_OK)
        etc = d(root + "/@appconf/com.yu.yuzip")
        var = d(root + "/@appdata/com.yu.yuzip")
        logf = os.path.join(root, "uninstall.log")
        record = os.path.join(root, "main-calls.log")
        env = dict(TRIM_APPDEST=appdest, TRIM_PKGETC=etc, TRIM_PKGVAR=var,
                   TRIM_TEMP_LOGFILE=logf, STUB_LOG=record)

        # 1) uninstall_init 与 main 同在 <root>/cmd/，优先 $(dirname "$0")/main。
        run(init_p, wizard_uninstall_action="delete", **env)
        expected_main = os.path.realpath(os.path.join(cmd_dir, "main"))
        with open(record) as fh:
            calls = fh.read().splitlines()
        assert calls == ["%s stop" % expected_main], calls

        # 2) 脚本不在 cmd/ 时，回退 ${TRIM_APPDEST%/}/../cmd/main 同样调到 <root>/cmd/main。
        run(INIT, wizard_uninstall_action="keep", **env)
        with open(record) as fh:
            calls = fh.read().splitlines()
        assert calls == ["%s stop" % expected_main] * 2, calls
        assert os.path.exists(os.path.join(etc, ".YuZip-uninstall-action"))
        assert os.path.exists(os.path.join(var, ".YuZip-uninstall-action"))
        with open(logf) as fh:
            assert "action=delete" in fh.read()
        return "两种定位方式均调用 <root>/cmd/main stop 且仅调用一次"


check("uninstall_init calls sibling/fallback main stop", test_uninstall_init_calls_main_stop_and_fallback)


def test_uninstall_init_stop_failure_fallback_and_safety():
    with tmpdir() as root:
        init_p, _, appdest, _ = make_layout(root, RECORDING_MAIN_FAIL)
        var = d(root + "/@appdata/com.yu.yuzip")
        logf = os.path.join(root, "uninstall.log")
        record = os.path.join(root, "main-calls.log")

        # A. main stop 失败，但 app.pid 指向真实存活的『本应用 server.py』子进程 → 兜底停掉并 exit 0。
        proc = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(60)", os.path.join(appdest, "server.py")],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            touch(os.path.join(var, "app.pid"), str(proc.pid))
            run(init_p, wizard_uninstall_action="keep", TRIM_APPDEST=appdest,
                TRIM_PKGVAR=var, TRIM_TEMP_LOGFILE=logf, STUB_LOG=record)
            proc.wait(timeout=5)
            with open(logf) as fh:
                log_text = fh.read()
            assert "stop 返回非零" in log_text and "兜底停止本应用 PID" in log_text, log_text
            assert "action=keep" in log_text
            assert os.path.exists(os.path.join(var, ".YuZip-uninstall-action"))
        finally:
            stop_child(proc)

        # B. main stop 失败，app.pid 指向非本应用的自身测试子进程 → 绝不杀该进程，日志写明原因。
        for bad_pid_mode in ("foreign", "garbage"):
            proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"],
                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            try:
                pid_text = str(proc.pid) if bad_pid_mode == "foreign" else "-1"
                touch(os.path.join(var, "app.pid"), pid_text)
                log_before = os.path.getsize(logf) if os.path.exists(logf) else 0
                run(init_p, wizard_uninstall_action="delete", TRIM_APPDEST=appdest,
                    TRIM_PKGVAR=var, TRIM_TEMP_LOGFILE=logf, STUB_LOG=record)
                assert proc.poll() is None, "绝不能杀掉非本应用子进程"
                with open(logf) as fh:
                    fh.seek(log_before)
                    added = fh.read()
                assert "stop 返回非零" in added and "action=delete" in added, added
                if bad_pid_mode == "foreign":
                    assert "拒绝兜底 kill" in added, added
            finally:
                stop_child(proc)

        with open(record) as fh:
            calls = fh.read().splitlines()
        assert len(calls) == 3 and all(c.endswith(" stop") for c in calls), calls
        return "stop 失败兜底停服成功 exit 0；非本应用/非法 PID 不盲杀且原因写日志"


check("uninstall_init stop failure fallback and PID safety",
      test_uninstall_init_stop_failure_fallback_and_safety)

print("\n%d pass, %d fail" % (len(ok), len(fail)))
for n, e in fail:
    print(" -", n, e)
sys.exit(1 if fail else 0)
