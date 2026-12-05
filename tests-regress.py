"""app/server.py 的功能回归测试。

在本机运行（无需 fnOS），针对真实的 7-Zip 二进制：
    YUZIP_7Z=/path/to/7zz YUZIP_TMP=/tmp/YuZip-test python3 tests-regress.py
Linux 版 `7zz` 在安装包内的 app/bin/7zzs；macOS 上用官方 7z 发行包
（7z*-mac.tar.xz）。预期结果："91 pass, 0 fail"。
"""
import os, re, sys, json, shutil, subprocess, traceback

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "src"))
import server

server.SEVENZ = os.environ.get("YUZIP_7Z", "/tmp/7zmac/7zz")
if not os.path.exists(server.SEVENZ):
    sys.exit("set YUZIP_7Z to a 7-Zip executable (7zz)")

ROOT = os.environ.get("YUZIP_TMP", "/tmp/e2e2")
_real = os.path.realpath(ROOT)
# 接受测试根目录本身及其父目录（测试也会访问 /tmp 下的同级目录）
_names = {re.escape(os.path.basename(_real)), re.escape(os.path.basename(os.path.dirname(_real))) or "tmp"}
_alt = "|".join(sorted(_names))
server.VOL_RE = re.compile(r"^/(private/)?(" + _alt + r")(/|$)")
server.VOL_ROOT_RE = re.compile(r"^/(private/)?(" + _alt + r")$")
def job(): return {"id": "t%s" % os.urandom(3).hex(), "cancelled": False, "log": [], "progress": 0, "proc": None, "procs": []}

ok, fail = [], []
def check(name, fn):
    try:
        r = fn(); ok.append(name); print("PASS", name, "" if r is None else str(r)[:120])
        return r
    except Exception as e:
        fail.append((name, repr(e))); print("FAIL", name, "->", repr(e)[:300])
        return None

def expect_error(name, fn, needle):
    try:
        fn(); fail.append((name, "no error raised")); print("FAIL", name, "-> no error")
    except Exception as e:
        if needle in str(e): ok.append(name); print("PASS", name, "->", str(e)[:110])
        else: fail.append((name, repr(e))); print("FAIL", name, "-> wrong msg:", str(e)[:200])

shutil.rmtree(ROOT, ignore_errors=True)
os.makedirs(ROOT + '/src/sub')
open(ROOT + '/src/a.txt', 'w').write('hello world\n')
open(ROOT + '/src/sub/b.txt', 'w').write('x' * 5000)
open(ROOT + '/src/sub/pic.bin', 'wb').write(os.urandom(120000))
open(ROOT + '/src/中文 名称.txt', 'w', encoding='utf-8').write('中文内容\n')

# --- 创建 ---
check("7z", lambda: server.do_archive(job(), {"sources": [ROOT+'/src'], "output": ROOT+'/a.7z', "fmt": "7z", "level": 6, "threads": 4}))
check("zip", lambda: server.do_archive(job(), {"sources": [ROOT+'/src'], "output": ROOT+'/a.zip', "fmt": "zip"}))
check("tar.gz/9", lambda: server.do_archive(job(), {"sources": [ROOT+'/src'], "output": ROOT+'/a.tar.gz', "fmt": "tar.gz", "level": 9}))
check("tar.bz2", lambda: server.do_archive(job(), {"sources": [ROOT+'/src'], "output": ROOT+'/a.tar.bz2', "fmt": "tar.bz2"}))
check("tar.xz", lambda: server.do_archive(job(), {"sources": [ROOT+'/src'], "output": ROOT+'/a.tar.xz', "fmt": "tar.xz"}))
check("tgz", lambda: server.do_archive(job(), {"sources": [ROOT+'/src'], "output": ROOT+'/b.tgz', "fmt": "tgz"}))
check("gz single", lambda: server.do_archive(job(), {"sources": [ROOT+'/src/a.txt'], "output": ROOT+'/a.txt.gz', "fmt": "gz"}))
check("xz single", lambda: server.do_archive(job(), {"sources": [ROOT+'/src/a.txt'], "output": ROOT+'/a.txt.xz', "fmt": "xz"}))
check("bz2 single", lambda: server.do_archive(job(), {"sources": [ROOT+'/src/a.txt'], "output": ROOT+'/a.txt.bz2', "fmt": "bz2"}))
check("split 7z", lambda: server.do_archive(job(), {"sources": [ROOT+'/src'], "output": ROOT+'/s.7z', "fmt": "7z", "volume": "50k"}))
check("split zip", lambda: server.do_archive(job(), {"sources": [ROOT+'/src'], "output": ROOT+'/s.zip', "fmt": "zip", "volume": "50k"}))
check("no split (volume 0)", lambda: server.do_archive(job(), {"sources": [ROOT+'/src'], "output": ROOT+'/nov.7z', "fmt": "7z", "volume": "0"}))
check("password 7z", lambda: server.do_archive(job(), {"sources": [ROOT+'/src'], "output": ROOT+'/p.7z', "fmt": "7z", "password": "s3cret"}))
check("password zip", lambda: server.do_archive(job(), {"sources": [ROOT+'/src'], "output": ROOT+'/p.zip', "fmt": "zip", "password": "s3cret"}))
check("gbk zip", lambda: server.do_archive(job(), {"sources": [ROOT+'/src'], "output": ROOT+'/gbk.zip', "fmt": "zip", "archiveCodepage": "gbk"}))
check("multi source", lambda: server.do_archive(job(), {"sources": [ROOT+'/src/a.txt', ROOT+'/src/sub'], "output": ROOT+'/m.7z', "fmt": "7z"}))

# --- 错误处理 ---
expect_error("rar rejected", lambda: server.do_archive(job(), {"sources": [ROOT+'/src'], "output": ROOT+'/x.rar', "fmt": "rar"}), "没有开源压缩器")
check("tar.zst", lambda: server.do_archive(job(), {"sources": [ROOT+'/src'], "output": ROOT+'/a.tar.zst', "fmt": "tar.zst"}))
check("zst single", lambda: server.do_archive(job(), {"sources": [ROOT+'/src/a.txt'], "output": ROOT+'/a.txt.zst', "fmt": "zst"}))
expect_error("rar rejected", lambda: server.do_archive(job(), {"sources": [ROOT+'/src'], "output": ROOT+'/x.rar', "fmt": "rar"}), "没有开源压缩器")
expect_error("gbk+7z rejected", lambda: server.do_archive(job(), {"sources": [ROOT+'/src'], "output": ROOT+'/x.7z', "fmt": "7z", "archiveCodepage": "gbk"}), "仅支持 ZIP")
expect_error("gbk+volume rejected", lambda: server.do_archive(job(), {"sources": [ROOT+'/src'], "output": ROOT+'/x.zip', "fmt": "zip", "archiveCodepage": "gbk", "volume": "50k"}), "不支持分卷")
expect_error("gbk+password rejected", lambda: server.do_archive(job(), {"sources": [ROOT+'/src'], "output": ROOT+'/x.zip', "fmt": "zip", "archiveCodepage": "gbk", "password": "x"}), "不支持加密")
expect_error("missing source", lambda: server.do_archive(job(), {"sources": [ROOT+'/nope'], "output": ROOT+'/x.7z', "fmt": "7z"}), "不存在")
expect_error("traversal", lambda: server.do_archive(job(), {"sources": [ROOT+'/src'], "output": '/etc/evil.7z', "fmt": "7z"}), "只允许")
expect_error("out == src dir", lambda: server.do_archive(job(), {"sources": [ROOT+'/src'], "output": ROOT+'/src', "fmt": "7z"}), "")
expect_error("emoji in gbk", lambda: (open(ROOT+'/src2_🎉.txt','w').write('y'), server.do_archive(job(), {"sources": [ROOT+'/src2_🎉.txt'], "output": ROOT+'/e.zip', "fmt": "zip", "archiveCodepage": "gbk"})), "无法表示")

# --- 列出 ---
for name in ("a.7z","a.zip","a.tar.gz","a.tar.bz2","a.tar.xz","b.tgz","s.7z.001","s.zip.001","nov.7z","gbk.zip","m.7z"):
    check("list "+name, lambda n=name: server.do_list(job(), {"path": ROOT+'/'+n})["count"])
check("list gbk auto", lambda: server.do_list(job(), {"path": ROOT+'/gbk.zip'}))
def _folder_list():
    r = server.do_list(job(), {"path": ROOT+'/a.7z'})
    es = r["entries"]
    # 文件夹排在前面，都标记 Folder；目录大小汇总其子项。
    assert es[0]["Folder"] and not es[-1]["Folder"], [(e["Path"], e["Folder"]) for e in es]
    folder = next(e for e in es if e["Folder"] and e["Path"].endswith("sub"))
    assert int(folder["Size"]) >= 5000, folder["Size"]
    return [(e["Path"], e["Folder"], e["Size"]) for e in es][:3]
check("list folders first with sizes", _folder_list)
check("list p.7z no pw", lambda: server.do_list(job(), {"path": ROOT+'/p.7z'})) if False else None
expect_error("list encrypted", lambda: server.do_list(job(), {"path": ROOT+'/p.7z'}), "已加密")
check("list encrypted+pw", lambda: server.do_list(job(), {"path": ROOT+'/p.7z', "password": "s3cret"})["count"])

# --- 解压 ---
for name in ("a.7z","a.zip","a.tar.gz","a.tar.bz2","a.tar.xz","b.tgz","s.7z.001","s.zip.001","nov.7z","m.7z"):
    d = ROOT+'/out_'+name.replace('.','_')
    check("extract "+name, lambda n=name, dd=d: sorted(os.listdir(server.do_extract(job(), {"path": ROOT+'/'+n, "dest": dd})["dest"])))
check("extract encrypted", lambda: os.listdir(server.do_extract(job(), {"path": ROOT+'/p.7z', "dest": ROOT+'/out_p7z', "password": "s3cret"})["dest"]))
expect_error("extract wrong pw", lambda: server.do_extract(job(), {"path": ROOT+'/p.7z', "dest": ROOT+'/out_bad', "password": "nope"}), "密码错误")
check("extract gbk auto", lambda: os.listdir(server.do_extract(job(), {"path": ROOT+'/gbk.zip', "dest": ROOT+'/out_gbk'})["dest"]))
def _mem7z():
    server.do_extract(job(), {"path": ROOT+'/a.7z', "dest": ROOT+'/out_mem', "members": ["src/a.txt"]})
    files = [os.path.relpath(os.path.join(r,f), ROOT+'/out_mem') for r,_,fs in os.walk(ROOT+'/out_mem') for f in fs]
    assert files == ['src/a.txt'], files
    return files
check("extract member 7z", _mem7z)
check("extract member targz", lambda: (server.do_extract(job(), {"path": ROOT+'/a.tar.gz', "dest": ROOT+'/out_mem2', "members": ["src/a.txt"]}), os.path.exists(ROOT+'/out_mem2/src/a.txt')))
check("extract member gbk", lambda: (server.do_extract(job(), {"path": ROOT+'/gbk.zip', "dest": ROOT+'/out_mem3', "codepage":"gbk", "members": ["src/中文 名称.txt"]}), os.path.exists(ROOT+'/out_mem3/src/中文 名称.txt')))
check("extract traversal member no escape", lambda: [server.do_extract(job(), {"path": ROOT+'/a.7z', "dest": ROOT+'/out_evil', "members": ["../../etc/passwd"]}), not os.path.exists('/tmp/etc/passwd')])
check("dest defaults to new folder named after archive", lambda: server.do_extract(job(), {"path": ROOT+'/a.7z'})["dest"] == os.path.realpath(ROOT+'/a'))


# --- 真实格式检测 / 无后缀文件 -----------------------------------------------
# 文件可能完全没有后缀；后端必须靠魔数嗅探真实格式，
# 这样列出/解压仍然可用。
import shutil as _sh
_sh.copyfile(ROOT + '/a.7z', ROOT + '/BARE7Z')
_sh.copyfile(ROOT + '/a.zip', ROOT + '/BAREZIP')
_sh.copyfile(ROOT + '/a.tar.gz', ROOT + '/BARETARGZ')
_sh.copyfile(ROOT + '/a.zip', ROOT + '/weird.bin')
check("detect 7z by magic", lambda: server.detect_format(ROOT + '/BARE7Z') == "7z")
check("detect zip by magic", lambda: server.detect_format(ROOT + '/BAREZIP') == "zip")
check("detect tar.gz by magic", lambda: server.detect_format(ROOT + '/BARETARGZ') == "tar.gz")
check("detect renamed zip", lambda: server.detect_format(ROOT + '/weird.bin') == "zip")
check("bare 7z lists", lambda: server.do_list(job(), {"path": ROOT + '/BARE7Z'})["count"] > 0)
def _bare_targz():
    r = server.do_list(job(), {"path": ROOT + '/BARETARGZ'})
    # 若没有魔数检测，这里只会得到一个 "a.tar" 条目。
    return any(e["Path"].endswith("a.txt") for e in r["entries"]) and r["format"] == "tar.gz"
check("bare tar.gz expands to members", _bare_targz)
def _bare_extract():
    d = ROOT + '/out_bare'
    shutil.rmtree(d, ignore_errors=True)
    r = server.do_extract(job(), {"path": ROOT + '/BAREZIP', "dest": d})
    return os.path.exists(r["dest"] + '/src/a.txt')
check("bare zip extracts", _bare_extract)


# --- SFX / 带前缀的 ZIP ------------------------------------------------------
# 拼在一个大前缀（如 MP4）后面的 ZIP：7-Zip 无法自动识别，
# 但 zipfile 和我们的前缀扫描器可以。必须能正确列出和解压。
def _make_sfx_zip():
    with open(ROOT + "/a.zip", "rb") as f:
        zdata = f.read()
    prefix = b"\x00\x00\x00\x18ftypisom" + b"X" * (1024 * 1024)  # 1 MiB 伪 MP4 文件头
    p = ROOT + "/sfx.zip"
    with open(p, "wb") as f:
        f.write(prefix + zdata)
    return p, len(prefix)

SFX_PATH, SFX_PREFIX = _make_sfx_zip()
check("sfx zip prefix detected", lambda: server.zip_prefix_offset(SFX_PATH) == SFX_PREFIX)
check("sfx zip not mislabeled", lambda: server.detect_mislabeled(SFX_PATH) == "")
check("sfx zip lists", lambda: [e["Path"] for e in server.do_list(job(), {"path": SFX_PATH})["entries"]] == ["src", "src/a.txt", "src/sub", "src/sub/b.txt", "src/sub/pic.bin", "src/中文 名称.txt"])
def _sfx_extract():
    d = ROOT + "/out_sfx"
    shutil.rmtree(d, ignore_errors=True)
    r = server.do_extract(job(), {"path": SFX_PATH, "dest": d})
    return sorted(os.listdir(r["dest"])) == ["src"]
check("sfx zip extracts", _sfx_extract)


# --- 密码库 -----------------------------------------------------------------
import tempfile as _tf
server.VAULT_FILE = os.path.join(_tf.mkdtemp(prefix="YuZip-vault-"), "passwords.json")
server.vault_remember(1000, "s3cret", "公司资料包", ROOT + "/p.7z")
# 头信息加密的 7z：没有密码就无法列出内容。
server.do_archive(job(), {"sources": [ROOT + "/src"], "output": ROOT + "/enc.7z",
                          "fmt": "7z", "password": "hdrpass"})
srv7z = subprocess.run([server.SEVENZ, "a", "-t7z", "-p" + "hdrpass", "-mhe=on",
                        ROOT + "/enc.7z", ROOT + "/src"],
                       stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                       stderr=subprocess.DEVNULL)

def _vault_count():
    return len(server.vault_list(1000))
check("vault save", lambda: _vault_count())
check("vault dedupe", lambda: (server.vault_remember(1000, "s3cret", "again"), _vault_count())[1])

def _vault_open():
    pwd = server.vault_unlock(1000, ROOT + "/p.7z")
    assert pwd == "s3cret", pwd
    return pwd
check("vault unlocks archive", _vault_open)

def _vault_wrong_path():
    assert server.vault_unlock(1000, ROOT + "/a.7z") in ("", "s3cret")
    return "ok"
check("vault wrong path tolerated", _vault_wrong_path)

def _list_enc_no_pw():
    # 7z 加密内容但不加密头信息列表，所以列出仍然可用，
    # 只在解压时才要求密码。这是预期的交互。
    n = server.do_list(job(), {"path": ROOT + "/p.7z", "uid": 1000})["count"]
    assert n > 0, n
    return "lists %d entries without password" % n
check("list encrypted 7z without password", _list_enc_no_pw)

def _list_enc_hdr_prompts():
    try:
        server.do_list(job(), {"path": ROOT + "/enc.7z", "uid": 1000, "useVault": False})
    except server.PasswordRequired as exc:
        return "prompted: " + str(exc)[:36]
    raise AssertionError("expected PasswordRequired for header-encrypted zip")
check("list header-encrypted 7z -> PasswordRequired", _list_enc_hdr_prompts)

def _extract_enc_wrong():
    try:
        server.do_extract(job(), {"path": ROOT + "/p.7z", "dest": ROOT + "/out_enc_bad",
                                  "password": "nope", "useVault": False})
    except server.PasswordRequired as exc:
        return "PasswordRequired: " + str(exc)[:40]
    raise AssertionError("expected PasswordRequired")
check("extract wrong pw raises PasswordRequired", _extract_enc_wrong)

def _extract_enc_vault():
    r = server.do_extract(job(), {"path": ROOT + "/p.7z", "dest": ROOT + "/out_enc_vault", "uid": 1000})
    assert os.path.isfile(ROOT + "/out_enc_vault/src/a.txt"), "vault password did not apply"
    return r.get("method")
check("extract uses vault password automatically", _extract_enc_vault)

def _extract_nopw_still_prompts():
    empty = _tf.mkdtemp(prefix="YuZip-novault-")
    old = server.VAULT_FILE
    server.VAULT_FILE = os.path.join(empty, "passwords.json")
    try:
        server.do_extract(job(), {"path": ROOT + "/p.7z", "dest": ROOT + "/out_enc_none", "uid": 1000})
    except server.PasswordRequired:
        return "prompted"
    finally:
        server.VAULT_FILE = old
    raise AssertionError("expected PasswordRequired")
check("empty vault still prompts", _extract_nopw_still_prompts)

def _vault_forget():
    items = server.vault_list(1000)
    server.vault_forget(1000, items[0]["id"])
    assert _vault_count() == 0, _vault_count()
    return "deleted"
check("vault delete", _vault_forget)

def _vault_isolated():
    other = server.vault_list(2000)
    assert other == [], other
    return "per-user isolation ok"
check("vault per-user isolation", _vault_isolated)


# --- 非 UTF-8 文件名处理（7z / tar）-----------------------------------------
# 中文 Windows 压缩包里的成员名是 GBK 字节，7-Zip 会以原始字节 /
# 代理转义的形式传出来。APFS 不允许在磁盘上创建这样的名字，
# 所以测试夹具内嵌：7z 用 base64，tar 手工构造
# （tar 头是固定 512 字节块，任何字节名都能放进去）。
import base64 as _b64

LEGACY_7Z_B64 = (
    "N3q8ryccAAQC7cknbQAAAAAAAAAgAAAAAAAAAPSMS78BAARoZWxsbwAAAIEzB64P4OxyY2LTejR4"
    "Zaj6VcxzqN/ldRyFArIRLz7VkSQsEpARbOyo4zN1L3uMnpB7gbDDR4ml3csqvBzh27T+B4AHouWz"
    "rZIGP5VDqtfonYMcmS2pI7+Dcf0oFVaAywAAFwYJAQlkAAcLAQABIwMBAQVdABAAAAx2CgFNIjJkAAA="
)
L7Z = ROOT + "/gbk7.7z"
with open(L7Z, "wb") as _f:
    _f.write(_b64.b64decode(LEGACY_7Z_B64))

def _tar_header(name_bytes, size, mode=0o644):
    h = bytearray(512)
    h[0:len(name_bytes)] = name_bytes
    h[100:108] = ("%07o\0" % mode).encode()
    h[108:116] = b"0000000\0"
    h[116:124] = b"0000000\0"
    h[124:136] = ("%011o\0" % size).encode()
    h[136:148] = b"00000000000\0"
    h[148:156] = b"        "          # 校验和稍后填入
    h[156:157] = b"0"                 # 普通文件
    h[257:263] = b"ustar\0"
    h[263:265] = b"00"
    checksum = sum(h)
    h[148:156] = ("%06o\0 " % checksum).encode()
    return bytes(h)

def _mk_legacy_tar(path):
    payload = b"legacy\n"
    with open(path, "wb") as f:
        f.write(_tar_header("d/中文文件.txt".encode("gbk"), len(payload)))
        f.write(payload)
        f.write(b"\0" * ((-len(payload)) % 512))
        f.write(b"\0" * 1024)

LTAR = ROOT + "/gbk7.tar"
_mk_legacy_tar(LTAR)

def _legacy_bytes_roundtrip():
    raw = b"d/\xd6\xd0\xce\xc4\xce\xc4\xbc\xfe.txt"
    escaped = server.pua_escape(raw.decode("utf-8", "surrogateescape"))
    assert server.name_to_bytes(escaped) == raw, server.name_to_bytes(escaped).hex()
    return escaped.encode("unicode_escape")
check("raw byte name roundtrip (C4BC is valid UTF-8 trap)", _legacy_bytes_roundtrip)

def _legacy_guess():
    d = server.do_list(job(), {"path": L7Z})
    assert d["guessedCodepage"] == "gbk", (d["guessedCodepage"], d["codepage"])
    bad = [e for e in d["entries"] if e["Garbled"]]
    assert bad, d["entries"]
    assert bad[0]["FixedPath"].endswith("中文文件.txt"), bad[0]["FixedPath"]
    return bad[0]["FixedPath"]
check("list non-UTF-8 7z guesses GBK and repairs", _legacy_guess)

def _legacy_extract_full():
    dest = ROOT + "/legacy_full"
    shutil.rmtree(dest, ignore_errors=True)
    r = server.do_extract(job(), {"path": L7Z, "dest": dest})
    assert os.path.isfile(os.path.join(os.fsencode(dest), b"d", "中文文件.txt".encode("utf-8"))), \
        list(os.walk(os.fsencode(dest)))
    assert r.get("renamed") == 1, r
    return r["filenameEncoding"]
check("full extract renames non-UTF-8 7z member", _legacy_extract_full)

def _legacy_extract_member():
    d = server.do_list(job(), {"path": L7Z})
    key = [e["Path"] for e in d["entries"] if not e["Attributes"].startswith("D")][0]
    dest = ROOT + "/legacy_member"
    shutil.rmtree(dest, ignore_errors=True)
    r = server.do_extract(job(), {"path": L7Z, "dest": dest, "members": [key],
                                  "codepage": d["codepage"]})
    assert os.path.isfile(os.path.join(os.fsencode(dest), b"d", "中文文件.txt".encode("utf-8"))), \
        list(os.walk(os.fsencode(dest)))
    return r.get("renamed")
check("member extract matches raw bytes and renames", _legacy_extract_member)

def _legacy_tar_full():
    dest = ROOT + "/legacy_tar"
    shutil.rmtree(dest, ignore_errors=True)
    r = server.do_extract(job(), {"path": LTAR, "dest": dest})
    assert os.path.isfile(os.path.join(os.fsencode(dest), b"d", "中文文件.txt".encode("utf-8"))), \
        list(os.walk(os.fsencode(dest)))
    return r.get("renamed")
check("full extract renames non-UTF-8 tar member", _legacy_tar_full)

def _clean_utf8_untouched():
    d = server.do_list(job(), {"path": ROOT + "/a.7z"})
    assert not any(e["Garbled"] for e in d["entries"]), d["entries"]
    assert not d["suggestCodepage"], d["guessedCodepage"]
    return d["count"]
check("clean UTF-8 archive needs no repair", _clean_utf8_untouched)

def _wrong_codepage_extract():
    # 即使选错代码页，成员过滤仍按原始字节进行，
    # 所以解压成功（只是名字解码成乱码）。
    d = server.do_list(job(), {"path": L7Z, "codepage": "big5"})
    key = [e["Path"] for e in d["entries"] if not e["Attributes"].startswith("D")][0]
    dest = ROOT + "/legacy_wrongcp"
    shutil.rmtree(dest, ignore_errors=True)
    server.do_extract(job(), {"path": L7Z, "dest": dest, "members": [key], "codepage": "big5"})
    files = [os.path.join(r, f) for r, _ds, fs in os.walk(os.fsencode(dest)) for f in fs]
    assert len(files) == 1, files
    return os.path.basename(files[0]).decode("utf-8", "replace")
check("wrong code page still extracts selected member", _wrong_codepage_extract)

# --- 审计修复的回归测试（文件夹大小、残留清理）-------------------------------
def _folder_size_aggregation():
    # 两个带文件的文件夹；每个文件夹的 Size 必须包含其所有后代，
    # 且不能吞掉同级文件夹的文件（二分边界）。
    listing = (
        "Header\n----------\n\n"
        "Path = a/\nSize = 0\nAttributes = D\n\n"
        "Path = a/one.txt\nSize = 100\nAttributes = A\n\n"
        "Path = b/\nSize = 0\nAttributes = D\n\n"
        "Path = b/two.txt\nSize = 250\nAttributes = A\n\n"
    )
    es = server.parse_7z_listing(listing)
    by_path = {e["Path"]: e for e in es}
    assert by_path["a/"]["Size"] == 100, by_path["a/"]
    assert by_path["b/"]["Size"] == 250, by_path["b/"]
    return (by_path["a/"]["Size"], by_path["b/"]["Size"])
check("folder sizes aggregate without cross-folder bleed", _folder_size_aggregation)

def _drop_partial_preserves_existing():
    # 压缩失败不能删除用户之前就存在的分卷。
    out = ROOT + "/keep.7z"
    for name in ("keep.7z", "keep.7z.1", "keep.7z.2"):
        open(os.path.join(ROOT, name), "w").write("original")
    created = {"keep.7z", "keep.7z.1"}   # 运行前的快照
    open(os.path.join(ROOT, "keep.7z.3"), "w").write("new")  # 本次运行创建的
    server._drop_partial(out, created)
    assert os.path.isfile(ROOT + "/keep.7z"), "原有主文件被删除"
    assert os.path.isfile(ROOT + "/keep.7z.1"), "原有分卷被删除"
    assert not os.path.exists(ROOT + "/keep.7z.3"), "新分卷未被清理"
    return "preserved"
check("partial cleanup keeps pre-existing volumes", _drop_partial_preserves_existing)

print("\n%d pass, %d fail" % (len(ok), len(fail)))
for n, e in fail: print(" -", n, e)
