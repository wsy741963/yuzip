#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""密码库防误覆盖、ZipCrypto 单成员预筛、同步超时截止与设置落盘 fsync 独立回归测试。

纯标准库、无网络；所有文件均在 tempfile.TemporaryDirectory 下隔离。
运行：PYTHONDONTWRITEBYTECODE=1 python3 -B tools/test_vault_safety.py
"""
import base64
import builtins
import errno
import glob
import hashlib
import io
import json
import os
import stat
import struct
import sys
import tempfile
import time
import zipfile
from unittest import mock

sys.dont_write_bytecode = True
os.environ["PYTHONDONTWRITEBYTECODE"] = "1"

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SRC_DIR = os.path.join(REPO_ROOT, "src")


def _stub_ctr_xor(key, iv, data):
    """无原生 libyuzip_aes 环境下的可逆 CTR 风格异或流：只替代底层 AES 原语，保留上层 v2/HMAC 逻辑。"""
    if not data:
        return b""
    stream = bytearray()
    counter = 0
    while len(stream) < len(data):
        stream.extend(hashlib.sha256(key + iv + counter.to_bytes(16, "big")).digest())
        counter += 1
    return bytes(a ^ b for a, b in zip(data, stream))


def _native_cipher_usable(vault):
    try:
        sample = b"yuzip-vault-native-probe"
        key, iv = b"\x5a" * 32, b"\xa5" * 16
        enc = vault._vault_ctr_xor(key, iv, sample)
        return (isinstance(enc, bytes) and len(enc) == len(sample)
                and vault._vault_ctr_xor(key, iv, enc) == sample)
    except Exception:
        return False


def _assert(cond, msg=""):
    if not cond:
        raise AssertionError(msg or "assertion failed")


def _raises(exc_type, fn, needle=None):
    try:
        fn()
    except exc_type as exc:
        if needle is not None:
            _assert(needle in str(exc), "异常文案 %r 应含 %r" % (str(exc), needle))
        return exc
    raise AssertionError("应抛 %s，实际未抛" % exc_type.__name__)


class _FakeHandler:
    def __init__(self):
        self.code = None
        self.wfile = io.BytesIO()
        self._yz_responded = False

    def send_response(self, code):
        self.code = code

    def send_header(self, *_args):
        pass

    def end_headers(self):
        pass

    def payload(self):
        return json.loads(self.wfile.getvalue().decode("utf-8"))

    def raw(self):
        return self.wfile.getvalue().decode("utf-8")


def _build_zip(path, specs):
    """手工写最小合法 ZIP（支持 flag_bits/method/compress_size 精确指定；测试只读 infolist + mock run7z）。"""
    local_parts, central_parts, offset = [], [], 0
    for name, csz, fsz, method, flags in specs:
        name_b = name.encode("utf-8")
        crc = 0
        local_hdr = struct.pack("<IHHHHHIIIHH", 0x04034B50, 20, flags, method, 0, 0x21,
                                crc, csz, fsz, len(name_b), 0)
        body = b"\x00" * csz
        local_parts.append(local_hdr + name_b + body)
        external_attr = 0x10 if name.endswith("/") else 0
        central_hdr = struct.pack("<IHHHHHHIIIHHHHHII", 0x02014B50, 20, 20, flags, method,
                                  0, 0x21, crc, csz, fsz, len(name_b), 0, 0, 0, 0,
                                  external_attr, offset)
        central_parts.append(central_hdr + name_b)
        offset += len(local_hdr) + len(name_b) + len(body)
    cd = b"".join(central_parts)
    eocd = struct.pack("<IHHHHIIH", 0x06054B50, 0, 0, len(specs), len(specs), len(cd), offset, 0)
    with open(path, "wb") as fh:
        fh.write(b"".join(local_parts) + cd + eocd)
    return path


def main():
    with tempfile.TemporaryDirectory(prefix="yuzip-vault-safety-") as tmp:
        tmp_real = os.path.realpath(tmp)
        appdest = os.path.join(tmp_real, "appdest")
        pkgvar = os.path.join(tmp_real, "pkgvar")
        os.makedirs(appdest, mode=0o700)
        os.makedirs(pkgvar, mode=0o700)

        env_patch = {
            "TRIM_APPDEST": appdest,
            "TRIM_PKGVAR": pkgvar,
            "YUZIP_VAULT": os.path.join(pkgvar, "passwords.json"),
            "YUZIP_SETTINGS_FILE": os.path.join(pkgvar, "settings.json"),
            "YUZIP_TEMP_JOURNAL": os.path.join(pkgvar, "tempfiles.journal"),
            "YUZIP_PARALLEL_FILE": os.path.join(pkgvar, "parallel.json"),
            "YUZIP_DEV_NO_ACL": "1",
        }
        saved_env = {k: os.environ.get(k) for k in env_patch}
        os.environ.update(env_patch)
        sys.path.insert(0, SRC_DIR)

        saved_state = {}
        try:
            from yuzip_server import config as cfg
            from yuzip_server import http_helpers, http_server, settings as settings_mod, vault

            saved_state.update(
                VAULT_FILE=vault.VAULT_FILE,
                VAULT_KEY_FILE=vault.VAULT_KEY_FILE,
                TEMP_JOURNAL=vault.TEMP_JOURNAL,
                _VAULT_KEY=vault._VAULT_KEY,
                SETTINGS_FILE=settings_mod.SETTINGS_FILE,
                _vault_ctr_xor=vault._vault_ctr_xor,
                sig=vault._VAULT_CACHE.get("sig"),
                data=vault._VAULT_CACHE.get("data"),
                slot_deadline=getattr(cfg.SLOT_TLS, "deadline", None),
            )
            native_ok = _native_cipher_usable(vault)
            cipher_mode = "native"
            if not native_ok:
                vault._vault_ctr_xor = _stub_ctr_xor
                cipher_mode = "python-stub"
            print("INFO vault cipher mode:", cipher_mode)

            case_root = os.path.join(tmp_real, "cases")
            os.makedirs(case_root, mode=0o700)
            counter = {"n": 0}

            def reset_case():
                if vault._hit_timer is not None:
                    vault._hit_timer.cancel()
                    vault._hit_timer = None
                vault._pending_hits.clear()
                vault._VAULT_CACHE["sig"] = None
                vault._VAULT_CACHE["data"] = None
                vault._VAULT_KEY = None
                vault._VAULT_CORRUPT_BACKED_UP.clear()
                counter["n"] += 1
                d = os.path.join(case_root, "c%02d" % counter["n"])
                os.makedirs(d, mode=0o700)
                vault.VAULT_FILE = os.path.join(d, "passwords.json")
                vault.VAULT_KEY_FILE = vault.VAULT_FILE + ".key"
                vault.TEMP_JOURNAL = os.path.join(d, "tempfiles.journal")
                settings_mod.SETTINGS_FILE = os.path.join(d, "settings.json")
                if hasattr(cfg.SLOT_TLS, "deadline"):
                    delattr(cfg.SLOT_TLS, "deadline")
                return d

            passed = []

            def run_case(name, fn):
                d = reset_case()
                fn(d)
                passed.append(name)
                print("PASS", name)

            # ① 正常加密保存 → 重读 → 命中回写：密文可解、权限 0600
            def case_normal(d):
                assert vault.vault_remember(1001, "pass-one", "标签一") is True
                assert vault.vault_remember(1001, "中文密码二", "标签二") is True
                assert vault.vault_remember(2002, "other-user-pw", "他户") is True
                assert stat.S_IMODE(os.stat(vault.VAULT_FILE).st_mode) == 0o600
                assert stat.S_IMODE(os.stat(vault.VAULT_KEY_FILE).st_mode) == 0o600

                raw_text = open(vault.VAULT_FILE, encoding="utf-8").read()
                assert "pass-one" not in raw_text and "中文密码二" not in raw_text
                disk = json.loads(raw_text)
                assert "_vault_bad" not in raw_text
                for items in disk.values():
                    for it in items:
                        assert it["password"].startswith("enc:v2:"), it
                        assert vault._vault_dec(it["password"]) in (
                            "pass-one", "中文密码二", "other-user-pw")

                # 清缓存强制从磁盘重读
                vault._VAULT_CACHE["sig"] = None
                vault._VAULT_CACHE["data"] = None
                loaded = vault._vault_load()
                assert [it["password"] for it in loaded["1001"]] == ["pass-one", "中文密码二"]
                assert {it["password"] for it in vault.vault_list(1001)} == {"pass-one", "中文密码二"}

                st = {"autoPassword": True, "passwordOrder": "frequent"}
                vault._record_vault_hit(1001, {"password": "pass-one", "encoding": "utf-8"}, st)
                assert vault._pending_hits, "命中应进入待回写队列"
                if vault._hit_timer is not None:
                    vault._hit_timer.cancel()
                    vault._hit_timer = None
                vault._flush_vault_hits()

                after_text = open(vault.VAULT_FILE, encoding="utf-8").read()
                after = json.loads(after_text)
                assert "_vault_bad" not in after_text
                by_pwd = {}
                for it in after["1001"]:
                    assert it["password"].startswith("enc:v2:")
                    by_pwd[vault._vault_dec(it["password"])] = it
                assert set(by_pwd) == {"pass-one", "中文密码二"}, by_pwd
                assert by_pwd["pass-one"].get("hits") == 1, by_pwd["pass-one"]
                assert stat.S_IMODE(os.stat(vault.VAULT_FILE).st_mode) == 0o600
                leftovers = [n for n in os.listdir(d) if n.startswith(".YuZip-vault-")]
                assert not leftovers, leftovers

            run_case("正常保存重读与命中回写（0600 + 密文可解）", case_normal)

            # ② 篡改密文 HMAC 失败：坏项原密文绝不变 ""，列表/HTTP 不泄密文与 _vault_bad，坏密钥契约保留
            def case_tampered(d):
                vault.vault_remember(3101, "alpha-pw", "A1")
                vault.vault_remember(3101, "beta-pw", "A2")
                vault.vault_remember(3102, "gamma-pw", "B1")
                raw = json.loads(open(vault.VAULT_FILE, encoding="utf-8").read())
                a1_id, a2_id = raw["3101"][0]["id"], raw["3101"][1]["id"]
                ct_a1 = raw["3101"][0]["password"]
                body = bytearray(base64.b64decode(ct_a1[len("enc:v2:"):]))
                body[-1] ^= 0x01
                bad_ct = "enc:v2:" + base64.b64encode(bytes(body)).decode("ascii")
                raw["3101"][0]["password"] = bad_ct
                with open(vault.VAULT_FILE, "w", encoding="utf-8") as fh:
                    json.dump(raw, fh, ensure_ascii=False, indent=2)
                vault._VAULT_CACHE["sig"] = None
                vault._VAULT_CACHE["data"] = None

                # 内部 _vault_load 保留原密文 + _vault_bad 标记（深拷贝往返不丢）
                internal = vault._vault_load()
                a1_internal = [it for it in internal["3101"] if it["id"] == a1_id][0]
                assert a1_internal.get("_vault_bad") is True, a1_internal
                assert a1_internal["password"] == bad_ct
                again = vault._vault_load()
                a1_again = [it for it in again["3101"] if it["id"] == a1_id][0]
                assert a1_again.get("_vault_bad") is True and a1_again["password"] == bad_ct

                # 后台命中回写：有坏项时不改盘
                vault._pending_hits[("3101", a2_id)] = (2, time.time())
                before_flush = open(vault.VAULT_FILE, "rb").read()
                vault._flush_vault_hits()
                assert open(vault.VAULT_FILE, "rb").read() == before_flush, "坏项存在时 _flush_vault_hits 不应改写磁盘"

                # 保存另一条正常密码：坏项密文逐字保留，其余正常加密可解
                assert vault.vault_remember(3101, "delta-new-pw", "A3") is True
                saved_raw = json.loads(open(vault.VAULT_FILE, encoding="utf-8").read())
                raw_str = open(vault.VAULT_FILE, encoding="utf-8").read()
                assert "_vault_bad" not in raw_str and bad_ct not in json.dumps(vault.vault_list(3101))
                saved_items = {it["id"]: it for it in saved_raw["3101"]}
                assert saved_items[a1_id]["password"] == bad_ct, saved_items[a1_id]
                assert saved_items[a1_id]["password"] != ""
                plain_map = {it["id"]: vault._vault_dec(it["password"])
                             for it in saved_raw["3101"] if it["id"] != a1_id}
                assert plain_map[a2_id] == "beta-pw"
                new_entry = [it for it in saved_raw["3101"] if it["id"] not in (a1_id, a2_id)][0]
                assert plain_map[new_entry["id"]] == "delta-new-pw"

                # vault_list 脱敏：坏项 password="" 且无 _vault_bad，其余明文正常
                listed = vault.vault_list(3101)
                lmap = {it["id"]: it for it in listed}
                assert lmap[a1_id]["password"] == "" and "_vault_bad" not in lmap[a1_id]
                assert lmap[a2_id]["password"] == "beta-pw"
                assert bad_ct not in json.dumps(listed) and ct_a1 not in json.dumps(listed)

                # HTTP 列表/reveal 边界不泄露密文或内部标记
                h = _FakeHandler()
                http_server._post_vault(h, {"action": "list"}, 3101)
                assert h.code == 200, (h.code, h.raw())
                assert "_vault_bad" not in h.raw() and "enc:" not in h.raw() and bad_ct not in h.raw()
                assert all("password" not in it for it in h.payload()["items"])

                h = _FakeHandler()
                http_server._post_vault(h, {"action": "reveal", "id": a1_id}, 3101)
                assert h.code == 200 and h.payload()["password"] == ""
                assert bad_ct not in h.raw() and "_vault_bad" not in h.raw()

                h = _FakeHandler()
                http_server._post_vault(h, {"action": "reveal", "id": a2_id}, 3101)
                assert h.code == 200 and h.payload()["password"] == "beta-pw"

                # 自动候选绝不把坏项/密文/空串送进 7z 候选
                cands = settings_mod.password_candidates(
                    3101, "", settings={"autoPassword": True, "passwordOrder": "saved"})
                cand_pwds = [c["password"] for c in cands]
                assert "beta-pw" in cand_pwds and "delta-new-pw" in cand_pwds, cand_pwds
                assert bad_ct not in cand_pwds and "" not in cand_pwds, cand_pwds

                # 即使外部把含 _vault_bad 或 enc: 的项塞给 vault_list，候选生成也显式跳过
                fake_items = [
                    {"id": "x1", "password": bad_ct, "encoding": "utf-8", "_vault_bad": True},
                    {"id": "x2", "password": "enc:v2:unmarked", "encoding": "utf-8"},
                    {"id": "x3", "password": "", "encoding": "utf-8"},
                    {"id": "x4", "password": "ok-vault-pw", "encoding": "utf-8"},
                ]
                with mock.patch.object(vault, "vault_list", return_value=fake_items):
                    pwds = [c["password"] for c in settings_mod.password_candidates(
                        3101, "", settings={"autoPassword": True, "passwordOrder": "saved"})]
                assert pwds == ["ok-vault-pw"], pwds

                # vault_update 编辑坏项可自愈
                assert vault.vault_update(3101, a1_id, "repaired-pw", "修好一") is True
                raw_after_fix = json.loads(open(vault.VAULT_FILE, encoding="utf-8").read())
                fixed_item = [it for it in raw_after_fix["3101"] if it["id"] == a1_id][0]
                assert fixed_item["password"].startswith("enc:v2:")
                assert vault._vault_dec(fixed_item["password"]) == "repaired-pw"
                assert "_vault_bad" not in raw_after_fix["3101"][0]
                assert all("_vault_bad" not in it for items in vault._vault_load().values()
                           for it in items if isinstance(it, dict))

                # 旧格式坏密文（长度过短）也不落 "" 或明文
                legacy_ct = "enc:" + base64.b64encode(b"short").decode("ascii")
                with open(vault.VAULT_FILE, "r+", encoding="utf-8") as fh:
                    disk_now = json.load(fh)
                    fh.seek(0)
                    fh.truncate()
                    disk_now["3101"].append({"id": "legacybad", "password": legacy_ct, "label": "旧坏项"})
                    json.dump(disk_now, fh, ensure_ascii=False, indent=2)
                vault._VAULT_CACHE["sig"] = None
                vault._VAULT_CACHE["data"] = None
                vault.vault_remember(3101, "another-normal", "正常新项")
                disk_check = json.loads(open(vault.VAULT_FILE, encoding="utf-8").read())
                leg = [it for it in disk_check["3101"] if it["id"] == "legacybad"][0]
                assert leg["password"] == legacy_ct, leg

                # 密钥文件整体损坏/缺失：保持 tests-features.py 的 VaultKeyError 契约，且不毁库
                disk_before_key_loss = open(vault.VAULT_FILE, "rb").read()
                os.unlink(vault.VAULT_KEY_FILE)
                vault._VAULT_KEY = None
                vault._VAULT_CACHE["sig"] = None
                vault._VAULT_CACHE["data"] = None
                _raises(vault.VaultKeyError, lambda: vault.vault_list(3101), "密钥")
                _raises(vault.VaultKeyError, lambda: vault.vault_remember(3101, "x", "y"), "密钥")
                assert open(vault.VAULT_FILE, "rb").read() == disk_before_key_loss
                assert not os.path.exists(vault.VAULT_KEY_FILE)

            run_case("篡改密文/HMAC失败保留原密文、脱敏、坏密钥拒绝覆盖", case_tampered)

            # ③ open 抛 EMFILE 等非 FileNotFoundError OSError 时不返回 {} 不改盘；原子写失败清 tmp
            def case_oserror(d):
                vault.vault_remember(4101, "keep-safe-pw", "安全")
                before = open(vault.VAULT_FILE, "rb").read()
                items = json.loads(before.decode("utf-8"))["4101"]
                vault._pending_hits[("4101", items[0]["id"])] = (1, time.time())
                vault._VAULT_CACHE["sig"] = None
                vault._VAULT_CACHE["data"] = None

                real_open = builtins.open

                def fake_open(file, *args, **kwargs):
                    if os.fspath(file) == vault.VAULT_FILE:
                        raise OSError(errno.EMFILE, "Too many open files")
                    return real_open(file, *args, **kwargs)

                with mock.patch("builtins.open", side_effect=fake_open):
                    exc = _raises(OSError, vault._vault_load)
                    assert exc.errno == errno.EMFILE
                    vault._flush_vault_hits()  # 内部吞 OSError 只记日志，不写盘
                assert open(vault.VAULT_FILE, "rb").read() == before
                assert not [n for n in os.listdir(d) if n.startswith(".YuZip-vault-")]

                # FileNotFoundError 才返回 {}
                vault.VAULT_FILE = os.path.join(d, "absent.json")
                vault.VAULT_KEY_FILE = vault.VAULT_FILE + ".key"
                vault._VAULT_CACHE["sig"] = None
                vault._VAULT_CACHE["data"] = None
                assert vault._vault_load() == {}

                # _vault_save 在 os.replace 失败时清理 tmp、原文件不变
                vault.VAULT_FILE = os.path.join(d, "passwords.json")
                vault.VAULT_KEY_FILE = vault.VAULT_FILE + ".key"
                vault._VAULT_KEY = None
                vault._VAULT_CACHE["sig"] = None
                vault._VAULT_CACHE["data"] = None
                data = vault._vault_load()
                with mock.patch("os.replace", side_effect=OSError(errno.ENOSPC, "disk full")):
                    _raises(OSError, lambda: vault._vault_save(data))
                assert open(vault.VAULT_FILE, "rb").read() == before
                assert not [n for n in os.listdir(d) if n.startswith(".YuZip-vault-")]

            run_case("EMFILE/IO错误拒绝返回空库、原子写失败清理临时文件", case_oserror)

            # ④ 非法 JSON / 非 dict 根节点：抛错、留 .corrupt-* 幂等备份、绝不覆盖原文件
            def case_corrupt_json(d):
                bad_payload = b'{"4101": [{"id": "x", "password": "enc:v2:broken", '
                with open(vault.VAULT_FILE, "wb") as fh:
                    fh.write(bad_payload)
                vault._pending_hits[("4101", "x")] = (1, time.time())
                _raises(ValueError, vault._vault_load)
                vault._flush_vault_hits()
                assert open(vault.VAULT_FILE, "rb").read() == bad_payload

                backups = glob.glob(vault.VAULT_FILE + ".corrupt-*")
                assert len(backups) == 1, backups
                assert open(backups[0], "rb").read() == bad_payload
                assert stat.S_IMODE(os.stat(backups[0]).st_mode) == 0o600

                for _ in range(5):
                    _raises(ValueError, vault._vault_load)
                    vault._flush_vault_hits()
                assert glob.glob(vault.VAULT_FILE + ".corrupt-*") == backups or \
                    len(glob.glob(vault.VAULT_FILE + ".corrupt-*")) == 1

                # HTTP 列表遇到 JSON 损坏返回受控 400，原文件字节不动
                h = _FakeHandler()
                http_server._post_vault(h, {"action": "list"}, 4101)
                assert h.code == 400 and h.payload()["ok"] is False, (h.code, h.raw())
                assert open(vault.VAULT_FILE, "rb").read() == bad_payload

                # 合法 JSON 但根不是 dict：同样拒绝按 {} 处理
                non_dict = b'["not-a-dict"]'
                with open(vault.VAULT_FILE, "wb") as fh:
                    fh.write(non_dict)
                _raises(ValueError, vault._vault_load)
                vault._flush_vault_hits()
                assert open(vault.VAULT_FILE, "rb").read() == non_dict
                assert len(glob.glob(vault.VAULT_FILE + ".corrupt-*")) == 2

            run_case("JSON损坏保留现场与幂等备份、不被空库覆盖", case_corrupt_json)

            # ⑤ ZipCrypto 只测最小非目录非 AES 加密成员（compress_size 再 file_size），-spd 与 -- 位置正确
            def case_zipcrypto(d):
                chosen = "-t*?-win.txt"
                zpath = os.path.join(d, "multi.zip")
                specs = [
                    ("dir_entry/", 2, 0, 8, 0x801),          # 目录且体积更小：排除
                    ("aes_member.bin", 3, 10, 99, 0x801),    # AES method 99：排除
                    ("plain.txt", 1, 5, 8, 0x800),           # 未加密：排除
                    ("-lead*?.txt", 50, 90, 8, 0x801),       # compress_size 同为 50 但 file_size 更大
                    ("big_enc.bin", 800, 100, 8, 0x801),     # 压缩体积大：排除
                    (chosen, 50, 60, 8, 0x801),              # 最小 (compress_size, file_size) 且以 - 开头带通配符
                ]
                _build_zip(zpath, specs)
                with zipfile.ZipFile(zpath) as zf:
                    infos = zf.infolist()
                    assert len(infos) == 6 and infos[0].is_dir()
                    assert [i for i in infos if i.filename == chosen][0].compress_size == 50

                job = {"id": "zc-job", "cancelled": False}
                calls = []

                def fake_run7z(args, **kwargs):
                    calls.append((list(args), dict(kwargs)))
                    return (0, "7-Zip\nEverything is Ok\nFiles: 1\n")

                with mock.patch.object(settings_mod._yz_extract, "verify_aes_zip_password",
                                       return_value=None), \
                        mock.patch.object(settings_mod._yz_runner, "run7z", side_effect=fake_run7z):
                    verdict = settings_mod._verify_zipcrypto_with_7z(job, zpath, "pw123", "utf-8")
                    assert verdict is True, verdict
                    assert len(calls) == 1, calls
                    args, kwargs = calls[-1]
                    assert args[0] == "t" and "-spd" in args and "-bsp0" in args, args
                    assert "--" in args
                    idx = args.index("--")
                    assert args[idx:] == ["--", zpath, chosen], args
                    for other in ("dir_entry/", "aes_member.bin", "plain.txt", "-lead*?.txt", "big_enc.bin"):
                        assert other not in args, (other, args)
                    assert kwargs.get("stdin_data") == b"pw123\n" and kwargs.get("capture_log") is False

                    calls.clear()
                    assert settings_mod.candidate_password_ok(
                        job, zpath, {"password": "pw123", "encoding": "utf-8"}, uid=1001) is True
                    assert len(calls) == 1 and calls[0][0][calls[0][0].index("--"):] == ["--", zpath, chosen]

                    # 错密码 rc!=0 -> False
                    with mock.patch.object(settings_mod._yz_runner, "run7z",
                                           return_value=(2, "ERROR: Wrong password")) as m_wrong:
                        assert settings_mod._verify_zipcrypto_with_7z(job, zpath, "bad", "utf-8") is False
                        assert settings_mod.candidate_password_ok(
                            job, zpath, {"password": "bad", "encoding": "utf-8"}, uid=1001) is False
                        assert m_wrong.call_count == 2

                    # 环境/无法校验 -> None
                    with mock.patch.object(settings_mod._yz_runner, "run7z",
                                           side_effect=RuntimeError("7z missing")):
                        assert settings_mod._verify_zipcrypto_with_7z(job, zpath, "pw", "utf-8") is None
                    with mock.patch.object(settings_mod._yz_runner, "run7z",
                                           return_value=(0, "No files to process\n")):
                        assert settings_mod._verify_zipcrypto_with_7z(job, zpath, "pw", "utf-8") is None
                    calls.clear()
                    assert settings_mod._verify_zipcrypto_with_7z(job, zpath, "a\nb", "utf-8") is None
                    assert calls == []

                    # zip_open 异常时回退原整包测试语义
                    with mock.patch.object(settings_mod._yz_splitstream, "zip_open",
                                           side_effect=RuntimeError("bad central dir")):
                        calls.clear()
                        assert settings_mod._verify_zipcrypto_with_7z(job, zpath, "pw", "utf-8") is True
                        assert calls[0][0][calls[0][0].index("--"):] == ["--", zpath], calls

                    # sfx forced_type 保持在 -- 前
                    with mock.patch.object(settings_mod._yz_splitstream, "sfx_archive_path",
                                           return_value=(zpath, "zip:s10b")):
                        calls.clear()
                        settings_mod._verify_zipcrypto_with_7z(job, zpath, "pw", "utf-8")
                        a = calls[0][0]
                        assert "-tzip:s10b" in a and a.index("-tzip:s10b") < a.index("--"), a
                        assert a[a.index("--"):] == ["--", zpath, chosen], a

                # 纯 AES 包在 verify_aes 返回 None 时不走 ZipCrypto 7z 预筛
                aes_zip = _build_zip(os.path.join(d, "aes.zip"),
                                     [("a.bin", 10, 10, 99, 0x801)])
                with mock.patch.object(settings_mod._yz_extract, "verify_aes_zip_password",
                                       return_value=None), \
                        mock.patch.object(settings_mod._yz_runner, "run7z") as m_aes:
                    assert settings_mod.candidate_password_ok(
                        job, aes_zip, {"password": "pw", "encoding": "utf-8"}) is None
                    m_aes.assert_not_called()

            run_case("ZipCrypto最小非AES单成员预筛（-spd/--/返回值契约）", case_zipcrypto)

            # ⑥ auto_list_with_password 在 SLOT_TLS.deadline 过期时抛 TimeoutError 且不再跑后续 7z/测试
            def case_deadline(d):
                zpath = _build_zip(os.path.join(d, "auto.zip"), [
                    ("-t*?-win.txt", 50, 60, 8, 0x801),
                    ("other.bin", 200, 300, 8, 0x801),
                ])
                params = {"path": zpath, "uid": 1001, "password": "input-wrong"}
                job = {"id": "slot-job", "cancelled": False}
                cands = [
                    {"password": "cand-one", "encoding": "utf-8", "source": "vault"},
                    {"password": "cand-two", "encoding": "utf-8", "source": "vault"},
                ]
                settings_dict = dict(settings_mod.FEATURE_DEFAULTS, autoPassword=True,
                                     autoPasswordCache=False)

                # 场景 A：进入候选循环时 deadline 已过期 → 立即 TimeoutError，0 次后续测试/7z
                with mock.patch.object(settings_mod, "get_settings", return_value=settings_dict), \
                        mock.patch.object(settings_mod._yz_pathutil, "safe_path",
                                          side_effect=lambda p, must_exist=False: p), \
                        mock.patch.object(settings_mod, "_retry_passwords", return_value=cands), \
                        mock.patch.object(settings_mod, "_list_with_verified_password",
                                          side_effect=http_helpers.PasswordRequired("密码错误")) as m_list, \
                        mock.patch.object(settings_mod, "candidate_password_ok",
                                          wraps=settings_mod.candidate_password_ok) as m_cand, \
                        mock.patch.object(settings_mod._yz_runner, "run7z") as m_7z, \
                        mock.patch.object(settings_mod._yz_extract, "verify_aes_zip_password",
                                          return_value=None):
                    cfg.SLOT_TLS.deadline = time.monotonic() - 5.0
                    exc = _raises(TimeoutError,
                                  lambda: settings_mod.auto_list_with_password(job, params),
                                  "同步请求执行超时，请稍后重试")
                    assert isinstance(exc, TimeoutError)
                    assert m_list.call_count == 1, m_list.call_count  # 仅首次非重试调用
                    m_cand.assert_not_called()
                    m_7z.assert_not_called()

                    # 场景 B：第 1 个候选判错后 deadline 到期 → 第 2 个候选起 7z 前中止
                    m_list.reset_mock()
                    m_cand.reset_mock()
                    m_7z.reset_mock()

                    def expire_on_first(*_args, **_kwargs):
                        cfg.SLOT_TLS.deadline = time.monotonic() - 1.0
                        return False

                    m_cand.side_effect = expire_on_first
                    cfg.SLOT_TLS.deadline = time.monotonic() + 60.0
                    _raises(TimeoutError,
                            lambda: settings_mod.auto_list_with_password(job, dict(params)),
                            "同步请求执行超时，请稍后重试")
                    assert m_cand.call_count == 1, m_cand.call_count
                    assert m_list.call_count == 1, m_list.call_count
                    m_7z.assert_not_called()

                    # 场景 C：deadline 未过期 → 正常走候选循环逻辑（不受新检查误伤）
                    m_cand.reset_mock()
                    m_list.reset_mock()
                    m_cand.side_effect = None
                    m_cand.return_value = False
                    cfg.SLOT_TLS.deadline = time.monotonic() + 60.0
                    _raises(http_helpers.PasswordRequired,
                            lambda: settings_mod.auto_list_with_password(job, dict(params)))
                    assert m_cand.call_count == 2, m_cand.call_count

            run_case("SLOT_TLS.deadline 过期立刻 TimeoutError 且不继续跑 7z", case_deadline)

            # 附加：update_settings 落盘 fsync 与失败清理 tmp
            def case_settings_fsync(d):
                real_fsync = os.fsync
                seen = []

                def spy_fsync(fd):
                    seen.append(fd)
                    return real_fsync(fd)

                with mock.patch("os.fsync", side_effect=spy_fsync):
                    out = settings_mod.update_settings({"autoPassword": True, "foldedSettings": 12},
                                                       uid=5101)
                assert seen, "update_settings 应调用 fsync"
                assert out["autoPassword"] is True and out["foldedSettings"] == 12
                path = settings_mod._settings_path(5101)
                on_disk = json.load(open(path, encoding="utf-8"))
                assert on_disk["foldedSettings"] == 12
                assert stat.S_IMODE(os.stat(path).st_mode) == 0o600

                before = open(path, "rb").read()
                with mock.patch("os.replace", side_effect=OSError(errno.EIO, "io error")):
                    _raises(OSError, lambda: settings_mod.update_settings(
                        {"foldedSettings": 33}, uid=5101))
                assert open(path, "rb").read() == before
                leftover = [n for n in os.listdir(d) if n.startswith(".YuZip-settings-")]
                assert not leftover, leftover

            run_case("update_settings fsync 与异常清理临时文件", case_settings_fsync)

            print("ALL %d vault safety tests passed (cipher=%s)" % (len(passed), cipher_mode))
            return 0
        finally:
            if "vault" in locals():
                if vault._hit_timer is not None:
                    vault._hit_timer.cancel()
                    vault._hit_timer = None
                vault._pending_hits.clear()
                vault._VAULT_CACHE["sig"] = saved_state.get("sig")
                vault._VAULT_CACHE["data"] = saved_state.get("data")
                for attr in ("VAULT_FILE", "VAULT_KEY_FILE", "TEMP_JOURNAL", "_VAULT_KEY",
                             "_vault_ctr_xor"):
                    setattr(vault, attr, saved_state[attr])
                settings_mod.SETTINGS_FILE = saved_state["SETTINGS_FILE"]
            if "cfg" in locals():
                if saved_state.get("slot_deadline") is not None:
                    cfg.SLOT_TLS.deadline = saved_state["slot_deadline"]
                elif hasattr(cfg.SLOT_TLS, "deadline"):
                    delattr(cfg.SLOT_TLS, "deadline")
            for k, v in saved_env.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v
            if SRC_DIR in sys.path:
                sys.path.remove(SRC_DIR)


if __name__ == "__main__":
    sys.exit(main())
